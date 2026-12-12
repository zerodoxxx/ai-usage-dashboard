"""Focused tests for the provider-aware pricing catalog."""

from src.pricing import (
    MODEL_PRICING,
    PricingCatalog,
    PricingRates,
    calculate_cost,
    calculate_cost_strict,
    get_pricing,
    get_pricing_strict,
)


def test_catalog_resolves_provider_and_alias() -> None:
    catalog = PricingCatalog()
    catalog.register("claude-code", "claude-sonnet-4", {
        "uncached_input": 3.0,
        "cached_input": 0.3,
        "output": 15.0,
        "cache_creation": 3.75,
    }, aliases=("sonnet",))

    resolution = catalog.resolve("claude/sonnet")
    assert resolution.status == "known"
    assert resolution.provider == "claude"
    assert resolution.canonical_model == "claude-sonnet-4"
    assert resolution.rates == PricingRates(3.0, 0.3, 15.0, cache_creation=3.75)


def test_strict_api_distinguishes_unknown_and_unpriced() -> None:
    catalog = PricingCatalog()
    catalog.register("future-tool", "future-model", None)

    assert catalog.resolve("not-a-model").status == "unknown"
    unpriced = catalog.resolve("future-model", provider="future-tool")
    assert unpriced.status == "unpriced"
    assert unpriced.rates is None


def test_strict_cost_does_not_use_luna_for_unknown() -> None:
    result = calculate_cost_strict("made-up-model", 10, 20, 30)
    assert result["status"] == "unknown"
    assert result["cost_cached_usd"] is None
    assert result["cost_uncached_usd"] is None


def test_optional_cache_creation_is_included_in_strict_cost() -> None:
    catalog = PricingCatalog()
    catalog.register("claude", "claude-sonnet", PricingRates(3.0, 0.3, 15.0, cache_creation=3.75))
    result = calculate_cost_strict(
        "claude-sonnet", 1_000_000, 0, 0, cache_creation=1_000_000, catalog=catalog
    )
    assert result["status"] == "known"
    assert result["cost_cached_usd"] == 6.75

    normalized_result = calculate_cost_strict(
        "claude-sonnet", 1_000_000, 0, 0,
        cache_write=1_000_000,
        catalog=catalog,
    )
    assert normalized_result["cost_cached_usd"] == 6.75


def test_legacy_exports_and_fallbacks_remain_compatible() -> None:
    assert set(MODEL_PRICING["gpt-6-astra"]) == {"uncached_input", "cached_input", "output"}
    assert get_pricing("GPT-6-ASTRA") == MODEL_PRICING["gpt-6-astra"]
    assert get_pricing("unrecognized-model") == MODEL_PRICING["gpt-5.6-luna"]
    assert get_pricing_strict("unrecognized-model").status == "unknown"
    assert calculate_cost("gpt-6-astra", 1_000_000, 1_000_000, 1_000_000)["cost_cached_usd"] == 61.0


def test_current_claude_and_deepseek_models_have_pricing() -> None:
    opus = get_pricing_strict("claude-opus-5-20250514", provider="claude-code")
    assert opus.status == "known"
    assert opus.rates == PricingRates(
        5.0,
        0.5,
        25.0,
        cache_creation=6.25,
        cache_write_5m=6.25,
        cache_write_1h=10.0,
    )

    haiku = get_pricing_strict("claude-haiku-4-5-20251001", provider="claude")
    assert haiku.status == "known"
    assert haiku.rates == PricingRates(
        1.0,
        0.1,
        5.0,
        cache_creation=1.25,
        cache_write_5m=1.25,
        cache_write_1h=2.0,
    )

    flash = get_pricing_strict("deepseek-v4-flash", provider="deepseek")
    assert flash.status == "known"
    assert flash.rates == PricingRates(0.30, 0.006, 1.20)


def test_gpt6_sol_and_luna_have_pricing() -> None:
    sol = get_pricing_strict("gpt-6-sol", provider="codex")
    assert sol.status == "known"
    assert sol.canonical_model == "gpt-6-sol"
    assert sol.rates == PricingRates(2.00, 0.20, 10.00)

    sol_alias = get_pricing_strict("6-sol")
    assert sol_alias.status == "known"
    assert sol_alias.canonical_model == "gpt-6-sol"

    luna = get_pricing_strict("gpt-6-luna", provider="codex")
    assert luna.status == "known"
    assert luna.canonical_model == "gpt-6-luna"
    assert luna.rates == PricingRates(0.10, 0.01, 0.50)

    luna_alias = get_pricing_strict("6-luna")
    assert luna_alias.status == "known"
    assert luna_alias.canonical_model == "gpt-6-luna"


def test_claude_5_5_sonnet_and_opus_have_pricing() -> None:
    sonnet = get_pricing_strict("Claude Sonnet 5.5", provider="claude")
    assert sonnet.status == "known"
    assert sonnet.canonical_model == "Claude Sonnet 5.5"
    assert sonnet.rates == PricingRates(
        2.00,
        0.20,
        10.00,
        cache_creation=2.50,
        cache_write_5m=2.50,
        cache_write_1h=4.00,
    )

    sonnet_alias = get_pricing_strict("claude-sonnet-5-5", provider="claude-code")
    assert sonnet_alias.status == "known"
    assert sonnet_alias.canonical_model == "Claude Sonnet 5.5"
    assert sonnet_alias.rates == sonnet.rates

    sonnet_dated = get_pricing_strict("claude-sonnet-5-5-20260922")
    assert sonnet_dated.status == "known"
    assert sonnet_dated.canonical_model == "Claude Sonnet 5.5"

    sonnet_short = get_pricing_strict("sonnet 5.5")
    assert sonnet_short.status == "known"
    assert sonnet_short.canonical_model == "Claude Sonnet 5.5"

    opus = get_pricing_strict("Claude Opus 5.5", provider="claude")
    assert opus.status == "known"
    assert opus.canonical_model == "Claude Opus 5.5"
    assert opus.rates == PricingRates(
        4.00,
        0.20,
        20.00,
        cache_creation=5.00,
        cache_write_5m=5.00,
        cache_write_1h=8.00,
    )

    opus_alias = get_pricing_strict("claude-opus-5-5", provider="claude-code")
    assert opus_alias.status == "known"
    assert opus_alias.canonical_model == "Claude Opus 5.5"
    assert opus_alias.rates == opus.rates

    opus_dated = get_pricing_strict("claude-opus-5-5-20260922")
    assert opus_dated.status == "known"
    assert opus_dated.canonical_model == "Claude Opus 5.5"

    opus_short = get_pricing_strict("opus 5.5")
    assert opus_short.status == "known"
    assert opus_short.canonical_model == "Claude Opus 5.5"




def _astra_catalog(*extra_models: str) -> PricingCatalog:
    catalog = PricingCatalog()
    for model in ("gpt-6-astra", *extra_models):
        catalog.register("codex", model, uncached_input=2.0, cached_input=0.2, output=10.0, aliases=("astra",))
    return catalog


def test_bare_alias_does_not_absorb_different_explicit_gpt_version() -> None:
    catalog = _astra_catalog()

    assert catalog.resolve("gpt-6.3-astra").status == "unknown"
    assert catalog.resolve("openai/gpt-6.3-astra").status == "unknown"
    assert catalog.resolve("gpt-6.3-astra", provider="codex").rates is None


def test_exact_version_gains_rates_once_registered() -> None:
    catalog = _astra_catalog()
    catalog.register("codex", "gpt-6.3-astra", uncached_input=3.0, cached_input=0.3, output=15.0)

    resolution = catalog.resolve("gpt-6.3-astra")
    assert resolution.status == "known"
    assert resolution.canonical_model == "gpt-6.3-astra"
    assert resolution.rates == PricingRates(3.0, 0.3, 15.0)
    assert catalog.resolve("gpt-6-astra").canonical_model == "gpt-6-astra"


def test_known_and_dated_aliases_still_resolve() -> None:
    catalog = _astra_catalog()

    for name in ("astra", "gpt-6-astra", "codex/gpt-6-astra", "gpt-6-astra-2026-10-01", "astra-preview"):
        resolution = catalog.resolve(name)
        assert (resolution.status, resolution.canonical_model) == ("known", "gpt-6-astra"), name
