"""Resolved tariffs agree with the public per-event pricing boundary."""

import pytest

from src.pricing import (
    PricingCatalog,
    PricingRates,
    _event_tariff,
    calculate_event_cost_strict,
)


@pytest.mark.parametrize("provider,model,tier,size", [
    ("codex", "gpt-6-luna", None, None),
    ("codex", "gpt-6-luna", "fast", 272_001),
    ("codex", "gpt-5.5", "priority", 272_000),
    ("claude", "custom-claude", None, None),
])
@pytest.mark.parametrize("counts", [(0, 0, 0, 0, 0, 0), (7, 103, 13, 23, 9, 5), (200_000, 7, 42, 0, 0, 0)])
def test_tariff_matches_event_pricing(provider, model, tier, size, counts):
    catalog = PricingCatalog()
    catalog.register(provider, model, PricingRates(2.1, 0.17, 7.3, 0.3, 0.9, 0.42, 0.0))
    tariff = _event_tariff(model, provider, tier, size, "2026-12-01T00:00:00+00:00", catalog=catalog)
    assert tariff is not None
    u, c, o, w, w5, w1 = counts
    actual = tariff.charge(u, c, o, w, w5, w1)
    expected = calculate_event_cost_strict(model, u, c, o, provider=provider, cache_write=w,
        cache_write_5m=w5, cache_write_1h=w1, service_tier=tier, request_input_tokens=size,
        timestamp="2026-12-01T00:00:00+00:00", catalog=catalog, include_cost_breakdown=True)
    assert tariff.model == expected["canonical_model"]
    assert actual == (expected["cost_cached_usd"], expected["cost_uncached_usd"],
                      expected["savings_usd"], expected["_cost_split_usd"])


def test_unsupported_tariffs_are_not_cached():
    catalog = PricingCatalog()
    catalog.register("codex", "gpt-5.5", PricingRates(1, .1, 2))
    catalog.register("codex", "future", None)
    catalog.register("deepseek", "deepseek-model", PricingRates(1, .1, 2),
                     off_peak_rates=PricingRates(.5, .05, 1))
    assert _event_tariff("missing", "codex", None, None, None, catalog=catalog) is None
    assert _event_tariff("future", "codex", None, None, None, catalog=catalog) is None
    assert _event_tariff("gpt-5.5", "codex", "ultrafast", None, None, catalog=catalog) is None
    assert _event_tariff("gpt-5.5", "codex", "fast", 272_001, None, catalog=catalog) is None
    assert _event_tariff("deepseek-model", "deepseek", None, None, "2026-12-01T00:00:00+00:00", catalog=catalog) is None


@pytest.mark.parametrize("rates", [
    PricingRates(0, 0, 0),
    PricingRates(1.1, .13, 6.2),
    PricingRates(1.1, .13, 6.2, cache_write=2.0),
    PricingRates(1.1, .13, 6.2, cache_creation=.0),
    PricingRates(1.1, .13, 6.2, cache_write_5m=3, cache_write_1h=4),
])
def test_tariff_falls_back_to_the_same_effective_write_rates(rates):
    import random

    rng = random.Random(84)
    catalog = PricingCatalog()
    catalog.register("claude", "model", rates, aliases=("alias",))
    tariff = _event_tariff("alias", "claude", None, None, None, catalog=catalog)
    assert tariff is not None
    for _ in range(100):
        u, c, o, w5, w1, generic = (rng.randrange(1_000_000) for _ in range(6))
        w = w5 + w1 + generic
        expected = calculate_event_cost_strict(
            "alias", u, c, o, provider="claude", cache_write=w, cache_write_5m=w5,
            cache_write_1h=w1, catalog=catalog, include_cost_breakdown=True,
        )
        assert tariff.charge(u, c, o, w, w5, w1) == (
            expected["cost_cached_usd"], expected["cost_uncached_usd"],
            expected["savings_usd"], expected["_cost_split_usd"],
        )
