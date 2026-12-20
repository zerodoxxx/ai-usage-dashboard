"""Tests for task-cost-first model routing simulation math."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from src.parsers.routing_simulator import simulate_model_routing
from src.pricing import PricingCatalog, calculate_cost_strict

M = 1_000_000


@pytest.fixture
def catalog() -> PricingCatalog:
    catalog = PricingCatalog()
    catalog.register(
        "claude",
        "Claude Opus 5.5",
        {"uncached_input": 4.0, "cached_input": 0.20, "output": 20.0},
        aliases=("claude-opus-5-5",),
    )
    catalog.register(
        "claude",
        "Claude Sonnet 5.5",
        {"uncached_input": 2.0, "cached_input": 0.20, "output": 10.0},
        aliases=("claude-sonnet-5-5",),
    )
    catalog.register(
        "codex",
        "gpt-6.2-sol",
        {"uncached_input": 3.0, "cached_input": 0.30, "output": 15.0},
        aliases=("GPT-6.2 Sol",),
    )
    catalog.register(
        "codex",
        "gpt-6.2-luna",
        {"uncached_input": 0.20, "cached_input": 0.02, "output": 1.0},
        aliases=("GPT-6.2 Luna",),
    )
    catalog.register(
        "codex",
        "gpt-5.6-terra",
        {"uncached_input": 2.0, "cached_input": 0.20, "output": 12.0},
        aliases=("terra", "GPT-5.6 Terra"),
    )
    catalog.register(
        "claude",
        "claude-unpriced-preview",
        None,
    )
    return catalog


class _CountingRow(Mapping[str, Any]):
    def __init__(self, name: str, cost_per_task: float, slug: str | None = None) -> None:
        self._data: dict[str, Any] = {
            "name": name,
            "slug": slug or name.lower().replace(" ", "-"),
            "cost_per_task": cost_per_task,
        }
        self.key_reads: Counter[str] = Counter()

    def __getitem__(self, key: str) -> Any:
        self.key_reads[key] += 1
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


def _aa_row(name: str, cost_per_task: float, slug: str | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "slug": slug or name.lower().replace(" ", "-"),
        "cost_per_task": cost_per_task,
    }


def _session(
    tool: str,
    sid: str,
    model: str,
    *,
    uncached_input: int = 0,
    cached_input: int = 0,
    output: int = 0,
    call_count: int = 1,
    reasoning_effort: str | None = None,
    usage_events: list[dict[str, Any]] | None = None,
    reported_cost: float | None = None,
    created_at: str = "2026-12-01T10:00:00Z",
    **extra: Any,
) -> dict[str, Any]:
    total_input = uncached_input + cached_input
    row: dict[str, Any] = {
        "id": sid,
        "tool": tool,
        "model": model,
        "created_at": created_at,
        "activity_at": created_at,
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "cache_write": 0,
        "cache_write_5m": 0,
        "cache_write_1h": 0,
        "total_input": total_input,
        "output": output,
        "total_tokens": total_input + output,
        "call_count": call_count,
    }
    if reported_cost is not None:
        row.update(
            {
                "reported_cost_usd": reported_cost,
                "cost_cached_usd": reported_cost,
                "cost_uncached_usd": reported_cost,
                "savings_usd": 0.0,
                "cost_source": "reported",
                "pricing_status": "reported",
            }
        )
    if reasoning_effort is not None:
        row["reasoning_effort"] = reasoning_effort
    if usage_events is not None:
        row["usage_events"] = usage_events
    row.update(extra)
    return row


def _event(
    model: str,
    *,
    uncached_input: int = 0,
    cached_input: int = 0,
    output: int = 0,
    call_count: int = 1,
    timestamp: str = "2026-12-01T10:00:00Z",
    **extra: Any,
) -> dict[str, Any]:
    input_tokens = uncached_input + cached_input
    return {
        "model": model,
        "timestamp": timestamp,
        "input_tokens": input_tokens,
        "uncached_input_tokens": uncached_input,
        "cached_input_tokens": cached_input,
        "cache_write_tokens": 0,
        "output_tokens": output,
        "total_tokens": input_tokens + output,
        "call_count": call_count,
        **extra,
    }


def test_task_ratio_basic_and_cache_preservation(catalog: PricingCatalog):
    # Claude Opus 5.5: 1M uncached ($4.00) + 1M cached ($0.20) + 0.2M output ($4.00) = $8.20 API
    # Uncached API = 2M * $4 + 0.2M * $20 = $12.00; cache savings = $3.80
    session = _session(
        "claude-code",
        "s1",
        "claude-opus-5-5",
        uncached_input=1_000_000,
        cached_input=1_000_000,
        output=200_000,
    )
    rows = (
        _aa_row("Claude Opus 5.5 (High)", 0.41),
        _aa_row("GPT-6.2 Luna (High)", 0.082),
    )

    result = simulate_model_routing(
        [session],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="gpt-6.2-luna",
        catalog=catalog,
        task_cost_rows=rows,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["baseline_cost_usd"] == pytest.approx(8.20)
    # 8.20 * (0.082 / 0.41) = 1.64
    assert result["simulated_cost_usd"] == pytest.approx(1.64)
    assert result["savings_usd"] == pytest.approx(6.56)
    assert result["cost_delta_usd"] == pytest.approx(-6.56)
    assert result["savings_pct"] == pytest.approx(80.0)
    assert result["routed"]["baseline_cost_usd"] == pytest.approx(8.20)
    assert result["routed"]["simulated_cost_usd"] == pytest.approx(1.64)

    assert result["estimate"] == {
        "method": "task",
        "reason": None,
        "source_name": "Claude Opus 5.5 (High)",
        "destination_name": "GPT-6.2 Luna (High)",
        "source_cost_per_task": pytest.approx(0.41),
        "destination_cost_per_task": pytest.approx(0.082),
        "estimated_tasks": pytest.approx(20.0),
    }

    assert result["cache_preservation"]["baseline_cost_uncached_usd"] == pytest.approx(12.0)
    assert result["cache_preservation"]["baseline_cache_savings_usd"] == pytest.approx(3.80)
    assert result["cache_preservation"]["simulated_cost_uncached_usd"] is None
    assert result["cache_preservation"]["simulated_cache_savings_usd"] is None


def test_role_selected_with_untouched_preserves_untouched_and_reported_untouched(catalog: PricingCatalog):
    driver = _session(
        "claude-code",
        "drv-1",
        "Claude Opus 5.5",
        uncached_input=1_000_000,
        reported_cost=9.50,
    )
    subagent = _session(
        "claude-code",
        "sub-1",
        "Claude Opus 5.5",
        uncached_input=1_000_000,
        output=100_000,  # API = 4.0 + 2.0 = $6.00
    )
    parents = {("claude", "sub-1"): ("claude", "drv-1")}
    rows = (
        _aa_row("Claude Opus 5.5 (High)", 0.30),
        _aa_row("Claude Sonnet 5.5 (High)", 0.15),
    )

    result = simulate_model_routing(
        [driver, subagent],
        source_model="Claude Opus 5.5",
        role="subagent",
        destination_model="Claude Sonnet 5.5",
        parents=parents,
        catalog=catalog,
        task_cost_rows=rows,
    )

    assert result["ok"] is True
    assert result["estimate"]["method"] == "task"
    assert result["routed"]["baseline_cost_usd"] == pytest.approx(6.00)
    assert result["routed"]["simulated_cost_usd"] == pytest.approx(3.00)
    assert result["untouched"]["cost_usd"] == pytest.approx(9.50)
    assert result["baseline_cost_usd"] == pytest.approx(15.50)
    assert result["simulated_cost_usd"] == pytest.approx(12.50)
    assert result["savings_usd"] == pytest.approx(3.00)
    assert result["cache_preservation"]["baseline_cost_uncached_usd"] == pytest.approx(15.50)
    assert result["cache_preservation"]["baseline_cache_savings_usd"] == pytest.approx(0.0)
    assert result["cache_preservation"]["simulated_cost_uncached_usd"] is None
    assert result["cache_preservation"]["simulated_cache_savings_usd"] is None


def test_api_vs_reported_and_mixed_baseline_compares_at_same_api_rates(catalog: PricingCatalog):
    # Strict catalog API cost for Claude Opus 5.5: 1M uncached ($4) + 100k output ($2) = $6.00
    # Reported cost is $25.00, mixed cost is $18.00.
    reported_sess = _session(
        "claude-code",
        "rep-1",
        "claude-opus-5-5",
        uncached_input=1_000_000,
        output=100_000,
        reported_cost=25.00,
    )
    mixed_sess = _session(
        "claude-code",
        "mix-1",
        "claude-opus-5-5",
        uncached_input=1_000_000,
        output=100_000,
        cost_cached_usd=18.00,
        cost_uncached_usd=18.00,
        savings_usd=0.0,
        cost_source="mixed",
    )

    # Equal CPTs: routed savings must be 0.0 (same API rates), NOT inflated by reported/mixed cost!
    equal_rows = (
        _aa_row("Claude Opus 5.5 (High)", 0.25),
        _aa_row("Claude Sonnet 5.5 (High)", 0.25),
    )
    task_res = simulate_model_routing(
        [reported_sess, mixed_sess],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=equal_rows,
    )
    assert task_res["ok"] is True
    assert task_res["estimate"]["method"] == "task"
    assert task_res["routed"]["baseline_cost_usd"] == pytest.approx(12.00)
    assert task_res["routed"]["simulated_cost_usd"] == pytest.approx(12.00)
    assert task_res["routed"]["savings_usd"] == pytest.approx(0.0)
    assert task_res["routed"]["savings_pct"] == pytest.approx(0.0)
    assert task_res["estimate"]["estimated_tasks"] == pytest.approx(48.0)

    # On token fallback (e.g. no task_cost_rows), reported & mixed baseline MUST be preserved!
    token_res = simulate_model_routing(
        [reported_sess, mixed_sess],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(),
    )
    assert token_res["ok"] is True
    assert token_res["estimate"]["method"] == "tokens"
    assert token_res["estimate"]["reason"] == "no_data"
    assert token_res["routed"]["baseline_cost_usd"] == pytest.approx(43.00)
    assert token_res["cache_preservation"]["simulated_cost_uncached_usd"] is not None
    assert token_res["cache_preservation"]["simulated_cache_savings_usd"] is not None


def test_strict_high_only_ignores_effort_and_rejects_neutral_substitution(catalog: PricingCatalog):
    mixed_session = _session(
        "codex",
        "mix-effort-1",
        "gpt-6.2-sol",
        uncached_input=2_000_000,
        call_count=2,
        reasoning_effort="low",
        usage_events=[
            _event("gpt-6.2-sol", uncached_input=1_000_000),
            _event("claude-opus-5-5", uncached_input=1_000_000),
        ],
    )
    rows = (
        _aa_row("GPT-6.2 Sol (High)", 0.30),
        _aa_row("GPT-6.2 Sol (Medium)", 0.15),
        _aa_row("Claude Opus 5.5", 0.99),
        _aa_row("Claude Opus 5.5 (High)", 0.20),
    )

    res = simulate_model_routing(
        [mixed_session],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="gpt-6.2-sol",
        catalog=catalog,
        task_cost_rows=rows,
    )
    assert res["ok"] is True
    assert res["estimate"] == {
        "method": "task",
        "reason": None,
        "source_name": "Claude Opus 5.5 (High)",
        "destination_name": "GPT-6.2 Sol (High)",
        "source_cost_per_task": pytest.approx(0.20),
        "destination_cost_per_task": pytest.approx(0.30),
        "estimated_tasks": pytest.approx(20.0),
    }
    assert res["routed"]["baseline_cost_usd"] == pytest.approx(4.00)
    assert res["routed"]["simulated_cost_usd"] == pytest.approx(6.00)

    # Without a High row for Claude Opus 5.5, neutral row must NOT be substituted -> unmatched.
    no_high = simulate_model_routing(
        [mixed_session],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="gpt-6.2-sol",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("GPT-6.2 Sol (High)", 0.30),
            _aa_row("Claude Opus 5.5", 0.20),
        ),
    )
    assert no_high["ok"] is True
    assert no_high["estimate"]["method"] == "tokens"
    assert no_high["estimate"]["reason"] == "unmatched"
    assert no_high["routed"]["simulated_cost_usd"] == pytest.approx(3.00)


def test_ambiguous_or_missing_high_falls_back_to_unmatched(catalog: PricingCatalog):
    src_sess = _session("claude-code", "s-src", "Claude Opus 5.5", uncached_input=1_000_000)
    dest_high = _session("codex", "s-dh", "gpt-6.2-sol", uncached_input=100_000, reasoning_effort="high")
    dest_med = _session("codex", "s-dm", "gpt-6.2-sol", uncached_input=100_000, reasoning_effort="medium")

    # Conflicting destination efforts still match unique High-to-High.
    matched = simulate_model_routing(
        [src_sess, dest_high, dest_med],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="gpt-6.2-sol",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("Claude Opus 5.5 (High)", 0.20),
            _aa_row("GPT-6.2 Sol (High)", 0.30),
            _aa_row("GPT-6.2 Sol (Medium)", 0.15),
        ),
    )
    assert matched["ok"] is True
    assert matched["estimate"]["method"] == "task"
    assert matched["estimate"]["destination_name"] == "GPT-6.2 Sol (High)"
    assert matched["routed"]["simulated_cost_usd"] == pytest.approx(6.00)

    # Duplicate High benchmark rows on destination -> ambiguous -> unmatched token fallback.
    dup_high = simulate_model_routing(
        [src_sess, dest_high, dest_med],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="gpt-6.2-sol",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("Claude Opus 5.5 (High)", 0.20),
            _aa_row("GPT-6.2 Sol (High)", 0.30),
            _aa_row("GPT-6.2 Sol (High, Default Fallback)", 0.32),
        ),
    )
    assert dup_high["ok"] is True
    assert dup_high["estimate"]["method"] == "tokens"
    assert dup_high["estimate"]["reason"] == "unmatched"
    assert dup_high["estimate"]["estimated_tasks"] is None
    assert dup_high["routed"]["simulated_cost_usd"] == pytest.approx(3.00)


def test_single_high_ratio_applies_across_mixed_and_missing_source_efforts(catalog: PricingCatalog):
    s_high = _session(
        "codex", "s-h", "gpt-6.2-sol", uncached_input=1_000_000, reasoning_effort="high"
    )  # API = $3.00
    s_med = _session(
        "codex", "s-m", "gpt-6.2-sol", uncached_input=1_000_000, reasoning_effort="medium"
    )  # API = $3.00
    s_none = _session(
        "codex", "s-n", "gpt-6.2-sol", uncached_input=1_000_000
    )  # API = $3.00

    rows_high = (
        _aa_row("GPT-6.2 Sol (High)", 0.30),
        _aa_row("GPT-6.2 Sol (Medium)", 0.15),
        _aa_row("Claude Sonnet 5.5 (High)", 0.10),
    )

    # All $9.00 of source API spend uses single High-to-High ratio (0.10 / 0.30).
    res = simulate_model_routing(
        [s_high, s_med, s_none],
        source_model="gpt-6.2-sol",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=rows_high,
    )
    assert res["ok"] is True
    assert res["estimate"]["method"] == "task"
    assert res["estimate"]["reason"] is None
    assert res["estimate"]["source_name"] == "GPT-6.2 Sol (High)"
    assert res["estimate"]["destination_name"] == "Claude Sonnet 5.5 (High)"
    assert res["estimate"]["estimated_tasks"] == pytest.approx(30.0)
    assert res["routed"]["baseline_cost_usd"] == pytest.approx(9.00)
    assert res["routed"]["simulated_cost_usd"] == pytest.approx(3.00)

    # Only Medium source row available (even when usage is medium) -> unmatched token fallback.
    med_only = simulate_model_routing(
        [s_med],
        source_model="gpt-6.2-sol",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("GPT-6.2 Sol (Medium)", 0.15),
            _aa_row("Claude Sonnet 5.5 (High)", 0.10),
        ),
    )
    assert med_only["ok"] is True
    assert med_only["estimate"]["method"] == "tokens"
    assert med_only["estimate"]["reason"] == "unmatched"
    assert med_only["routed"]["simulated_cost_usd"] == pytest.approx(2.00)


def test_identity_routing_with_task_rows_uses_identity_method(catalog: PricingCatalog):
    session = _session(
        "claude-code",
        "id-1",
        "claude-opus-5-5",
        uncached_input=1_000_000,
        reported_cost_usd=7.50,
        cost_cached_usd=7.50,
        cost_source="reported",
        pricing_status="reported",
    )
    rows = (_aa_row("Claude Opus 5.5 (High)", 0.25),)

    res = simulate_model_routing(
        [session],
        source_model="claude-opus-5-5",
        role="all",
        destination_model="Claude Opus 5.5",
        catalog=catalog,
        task_cost_rows=rows,
    )
    assert res["ok"] is True
    assert res["is_identity"] is True
    assert res["baseline_cost_usd"] == pytest.approx(7.50)
    assert res["simulated_cost_usd"] == pytest.approx(7.50)
    assert res["savings_usd"] == 0.0
    assert res["cache_preservation"]["simulated_cost_uncached_usd"] is not None
    assert res["estimate"] == {
        "method": "identity",
        "reason": None,
        "source_name": None,
        "destination_name": None,
        "source_cost_per_task": None,
        "destination_cost_per_task": None,
        "estimated_tasks": None,
    }


def test_unmatched_unpriced_partial_and_invalid_cpt_fallbacks(catalog: PricingCatalog):
    opus = _session("claude-code", "op-1", "Claude Opus 5.5", uncached_input=1_000_000)

    # Destination missing from AA snapshot -> unmatched
    unmatched = simulate_model_routing(
        [opus],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(_aa_row("Claude Opus 5.5 (High)", 0.25),),
    )
    assert unmatched["ok"] is True
    assert unmatched["estimate"]["method"] == "tokens"
    assert unmatched["estimate"]["reason"] == "unmatched"
    assert unmatched["routed"]["simulated_cost_usd"] == pytest.approx(2.00)

    # Source model is unpriced in catalog (reported cost only) -> strict API cost unavailable -> unpriced
    unpriced_sess = _session(
        "claude-code",
        "unp-1",
        "claude-unpriced-preview",
        uncached_input=1_000_000,
        reported_cost_usd=6.25,
        cost_cached_usd=6.25,
        cost_source="reported",
        pricing_status="reported",
    )
    unpriced = simulate_model_routing(
        [unpriced_sess],
        source_model="claude-unpriced-preview",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("claude-unpriced-preview (High)", 0.50),
            _aa_row("Claude Sonnet 5.5 (High)", 0.10),
        ),
    )
    assert unpriced["ok"] is True
    assert unpriced["estimate"]["method"] == "tokens"
    assert unpriced["estimate"]["reason"] == "unpriced"
    assert unpriced["routed"]["baseline_cost_usd"] == pytest.approx(6.25)
    assert unpriced["routed"]["simulated_cost_usd"] == pytest.approx(2.00)

    # Partial pricing: one priced session + one cost_available=False session
    unavailable = _session(
        "claude-code", "op-2", "Claude Opus 5.5", uncached_input=500_000, cost_available=False
    )
    partial = simulate_model_routing(
        [opus, unavailable],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("Claude Opus 5.5 (High)", 0.20),
            _aa_row("Claude Sonnet 5.5 (High)", 0.10),
        ),
    )
    assert partial["ok"] is True
    assert partial["status"] == "partial"
    assert partial["cost_complete"] is False
    assert partial["estimate"]["method"] == "task"
    assert partial["routed"]["baseline_cost_usd"] == pytest.approx(4.00)
    assert partial["routed"]["simulated_cost_usd"] == pytest.approx(2.00)
    assert partial["excluded"]["by_reason"]["unknown_source_price"]["uncached_input"] == 500_000


def test_no_intermediate_rounding(catalog: PricingCatalog):
    # 100 * 2,500 = 250k tokens * $4/M = $1.00 API; source_cpt=0.3, dest_cpt=2.1 -> exact $7.00
    # (intermediate 6-decimal rounding of 1.0 / 0.3 = 3.333333 would yield 6.999999 != 7.0).
    events = [
        _event("claude-opus-5-5", uncached_input=250_000 // 100)
        for _ in range(100)
    ]
    # 100 * 2500 = 250,000 tokens * $4/M = $1.00 API cost
    session = _session(
        "claude-code",
        "round-1",
        "Claude Opus 5.5",
        uncached_input=250_000,
        call_count=100,
        usage_events=events,
    )
    rows = (
        _aa_row("Claude Opus 5.5 (High)", 0.3),
        _aa_row("Claude Sonnet 5.5 (High)", 2.1),
    )

    res = simulate_model_routing(
        [session],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=rows,
    )

    exact_api = calculate_cost_strict("Claude Opus 5.5", 250_000, 0, 0, provider="claude", catalog=catalog)["cost_cached_usd"]
    assert exact_api == pytest.approx(1.0)
    # Must be 7.0 (NOT 6.999999 from intermediate rounding of 1.0 / 0.3!)
    assert res["routed"]["simulated_cost_usd"] == 7.0
    assert res["simulated_cost_usd"] == 7.0
    assert res["estimate"]["estimated_tasks"] == pytest.approx(1.0 / 0.3, rel=1e-12)


def test_invalid_cpt_no_matching_usage_and_insufficient_input(catalog: PricingCatalog):
    opus = _session("claude-code", "op-1", "Claude Opus 5.5", uncached_input=1_000_000)

    # Invalid cost_per_task (<= 0) is rejected by find_task_cost -> unmatched token fallback
    bad_cpt = simulate_model_routing(
        [opus],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=(
            _aa_row("Claude Opus 5.5 (High)", 0.0),
            _aa_row("Claude Sonnet 5.5 (High)", 0.10),
        ),
    )
    assert bad_cpt["ok"] is True
    assert bad_cpt["estimate"]["method"] == "tokens"
    assert bad_cpt["estimate"]["reason"] == "unmatched"
    assert bad_cpt["routed"]["simulated_cost_usd"] == pytest.approx(2.00)

    # No matching usage (e.g. role=subagent when only driver exists) -> token estimate, untouched intact
    no_match = simulate_model_routing(
        [opus],
        source_model="Claude Opus 5.5",
        role="subagent",
        destination_model="Claude Sonnet 5.5",
        parents={},
        catalog=catalog,
        task_cost_rows=(
            _aa_row("Claude Opus 5.5 (High)", 0.20),
            _aa_row("Claude Sonnet 5.5 (High)", 0.10),
        ),
    )
    assert no_match["ok"] is True
    assert no_match["status"] == "no_matching_usage"
    assert no_match["estimate"]["method"] == "tokens"
    assert no_match["untouched"]["cost_usd"] == pytest.approx(4.00)
    assert no_match["cache_preservation"]["simulated_cost_uncached_usd"] is not None

    # Failed simulation (unknown destination in pricing catalog)
    failed = simulate_model_routing(
        [opus],
        source_model="Claude Opus 5.5",
        role="all",
        destination_model="nonexistent-model",
        catalog=catalog,
        task_cost_rows=(_aa_row("Claude Opus 5.5 (High)", 0.20),),
    )
    assert failed["ok"] is False
    assert failed["status"] == "insufficient_input"
    assert "estimate" not in failed


def test_task_cost_rows_indexed_once_across_arbitrary_events_and_non_high_unmatched(
    catalog: PricingCatalog,
):
    events = [
        _event("gpt-6.2-sol", uncached_input=10_000, reasoning_effort=f"custom-effort-{i}")
        for i in range(30)
    ]
    session_30 = _session(
        "codex",
        "s-many-efforts",
        "gpt-6.2-sol",
        uncached_input=300_000,
        call_count=30,
        usage_events=events,
    )
    rows_30 = (
        _CountingRow("GPT-6.2 Sol (High)", 0.30),
        _CountingRow("GPT-6.2 Sol (Medium)", 0.15),
        _CountingRow("Claude Sonnet 5.5 (High)", 0.10),
    )

    res_30 = simulate_model_routing(
        [session_30],
        source_model="gpt-6.2-sol",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=rows_30,
    )
    assert res_30["ok"] is True
    assert res_30["estimate"]["method"] == "task"
    assert res_30["estimate"]["source_name"] == "GPT-6.2 Sol (High)"
    assert res_30["estimate"]["destination_name"] == "Claude Sonnet 5.5 (High)"
    for row in rows_30:
        assert dict(row.key_reads) == {"name": 1, "cost_per_task": 1}

    # Neutral destination row without (High) must NOT match and still reads each row once.
    rows_neutral = (
        _CountingRow("GPT-6.2 Sol (High)", 0.30),
        _CountingRow("Claude Sonnet 5.5", 0.10),
    )
    res_neutral = simulate_model_routing(
        [session_30],
        source_model="gpt-6.2-sol",
        role="all",
        destination_model="Claude Sonnet 5.5",
        catalog=catalog,
        task_cost_rows=rows_neutral,
    )
    assert res_neutral["ok"] is True
    assert res_neutral["estimate"]["method"] == "tokens"
    assert res_neutral["estimate"]["reason"] == "unmatched"
    for row in rows_neutral:
        assert dict(row.key_reads) == {"name": 1, "cost_per_task": 1}


def test_terra_low_and_unknown_to_sonnet_uses_high_to_high_despite_conflicting_destination_efforts(
    catalog: PricingCatalog,
):
    terra_low = _session(
        "codex",
        "terra-low",
        "terra",
        uncached_input=1_000_000,  # $2.00 API
        reasoning_effort="low",
    )
    terra_unknown = _session(
        "codex",
        "terra-unk",
        "gpt-5.6-terra",
        uncached_input=500_000,
        output=250_000,  # $1.00 + $3.00 = $4.00 API
    )
    sonnet_low = _session(
        "claude-code",
        "son-low",
        "claude-sonnet-5-5",
        uncached_input=100_000,  # $0.20 API
        reasoning_effort="low",
    )
    sonnet_max = _session(
        "claude-code",
        "son-max",
        "Claude Sonnet 5.5",
        uncached_input=100_000,  # $0.20 API
        reasoning_effort="max",
    )
    rows = (
        _aa_row("GPT-5.6 Terra (Low)", 0.05),
        _aa_row("GPT-5.6 Terra (Medium)", 0.15),
        _aa_row("GPT-5.6 Terra (High)", 0.30),
        _aa_row("GPT-5.6 Terra (Max)", 0.60),
        _aa_row("Claude Sonnet 5.5 (Low)", 0.04),
        _aa_row("Claude Sonnet 5.5 (Medium)", 0.08),
        _aa_row("Claude Sonnet 5.5 (High, Default Fallback)", 0.15),
        _aa_row("Claude Sonnet 5.5 (Max)", 0.35),
    )

    res = simulate_model_routing(
        [terra_low, terra_unknown, sonnet_low, sonnet_max],
        source_model="terra",
        role="all",
        destination_model="claude-sonnet-5-5",
        catalog=catalog,
        task_cost_rows=rows,
    )

    assert res["ok"] is True
    assert res["estimate"] == {
        "method": "task",
        "reason": None,
        "source_name": "GPT-5.6 Terra (High)",
        "destination_name": "Claude Sonnet 5.5 (High, Default Fallback)",
        "source_cost_per_task": pytest.approx(0.30),
        "destination_cost_per_task": pytest.approx(0.15),
        "estimated_tasks": pytest.approx(20.0),
    }
    assert res["routed"]["baseline_cost_usd"] == pytest.approx(6.00)
    assert res["routed"]["simulated_cost_usd"] == pytest.approx(3.00)
    assert res["untouched"]["cost_usd"] == pytest.approx(0.40)
    assert res["baseline_cost_usd"] == pytest.approx(6.40)
    assert res["simulated_cost_usd"] == pytest.approx(3.40)
    assert res["cache_preservation"]["simulated_cost_uncached_usd"] is None
    assert res["cache_preservation"]["simulated_cache_savings_usd"] is None


def test_task_cost_does_not_carry_fast_to_unsupported_destination(catalog: PricingCatalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1.0, 'cached_input': 0.05, 'output': 5.0})
    session = _session('codex', 'fast', 'gpt-6.1-terra', uncached_input=M,
                       usage_events=[_event('gpt-6.1-terra', uncached_input=M,
                                            metadata={'service_tier': 'priority'})])
    rows = (_aa_row('GPT-6.1 Terra (High)', 1.0), _aa_row('Claude Opus 5.5 (High)', 4.0))
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='Claude Opus 5.5', catalog=catalog,
                                    task_cost_rows=rows)
    assert result['estimate']['method'] == 'task'
    assert result['baseline_cost_usd'] == pytest.approx(2.0)
    assert result['simulated_cost_usd'] == pytest.approx(4.0)
    assert result['estimate']['estimated_tasks'] == pytest.approx(1.0)


def test_task_cost_preserves_mixed_tiers_for_supported_destination(catalog: PricingCatalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1.0, 'cached_input': 0.05, 'output': 5.0})
    events = [_event('gpt-6.1-terra', uncached_input=M, metadata={'service_tier': tier})
              for tier in ('default', 'priority')]
    session = _session('codex', 'mixed', 'gpt-6.1-terra', uncached_input=2 * M, usage_events=events)
    rows = (_aa_row('GPT-6.1 Terra (High)', 1.0), _aa_row('GPT-6.2 Sol (High)', 3.0))
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-6.2-sol', catalog=catalog,
                                    task_cost_rows=rows)
    assert result['estimate']['method'] == 'task'
    assert result['baseline_cost_usd'] == pytest.approx(3.0)
    assert result['simulated_cost_usd'] == pytest.approx(9.0)
    assert result['estimate']['estimated_tasks'] == pytest.approx(2.0)


def test_task_cost_ultrafast_unsupported_destination_uses_standard(catalog: PricingCatalog):
    catalog.register('codex', 'gpt-6.1-sol', {'uncached_input': 2.0, 'cached_input': 0.10, 'output': 10.0})
    event = _event('gpt-6.1-sol', uncached_input=M, metadata={'service_tier': 'ultrafast'})
    session = _session('codex', 'ultra', 'gpt-6.1-sol', uncached_input=M, usage_events=[event])
    rows = (_aa_row('GPT-6.1 Sol (High)', 2.0), _aa_row('Claude Opus 5.5 (High)', 4.0))
    result = simulate_model_routing([session], source_model='gpt-6.1-sol', role='all',
                                    destination_model='Claude Opus 5.5', catalog=catalog,
                                    task_cost_rows=rows)
    assert result['estimate']['method'] == 'task'
    assert result['baseline_cost_usd'] == pytest.approx(12.0)
    assert result['simulated_cost_usd'] == pytest.approx(4.0)
    assert result['estimate']['estimated_tasks'] == pytest.approx(1.0)


def test_task_cost_ultrafast_uses_destination_promotion(catalog: PricingCatalog):
    catalog.register('codex', 'gpt-6.1-sol', {'uncached_input': 2.0, 'cached_input': 0.10, 'output': 10.0})
    event = _event('gpt-6.1-sol', uncached_input=M, timestamp='2026-12-20T00:00:00Z',
                   metadata={'service_tier': 'ultrafast'})
    session = _session('codex', 'ultra', 'gpt-6.1-sol', uncached_input=M, usage_events=[event])
    rows = (_aa_row('GPT-6.1 Sol (High)', 2.0), _aa_row('GPT-6.2 Sol (High)', 3.0))
    result = simulate_model_routing([session], source_model='gpt-6.1-sol', role='all',
                                    destination_model='gpt-6.2-sol', catalog=catalog,
                                    task_cost_rows=rows)
    assert result['estimate']['method'] == 'task'
    assert result['baseline_cost_usd'] == pytest.approx(12.0)
    assert result['simulated_cost_usd'] == pytest.approx(9.0)
    assert result['estimate']['estimated_tasks'] == pytest.approx(1.0)


def test_unknown_source_tier_is_excluded_from_routing(catalog: PricingCatalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1.0, 'cached_input': 0.05, 'output': 5.0})
    event = _event('gpt-6.1-terra', uncached_input=M, metadata={'service_tier': 'unknown'})
    session = _session('codex', 'unknown-tier', 'gpt-6.1-terra', uncached_input=M, usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='Claude Opus 5.5', catalog=catalog,
                                    task_cost_rows=(_aa_row('GPT-6.1 Terra (High)', 1.0),
                                                    _aa_row('Claude Opus 5.5 (High)', 4.0)))
    assert result['ok'] is False
    assert 'unknown_source_price' in result['reasons']
