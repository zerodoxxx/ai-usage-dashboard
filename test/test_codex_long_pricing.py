import pytest

from src.pricing import PricingCatalog, PricingRates, calculate_cost_strict


def catalog(model, rates=PricingRates(8, .4, 40, cache_write=10, cache_creation=20, cache_write_5m=11, cache_write_1h=21)):
    c = PricingCatalog()
    c.register('openai', model, rates)
    return c


def event(*args, **kwargs):
    from src.pricing import calculate_event_cost_strict
    return calculate_event_cost_strict(*args, **kwargs)


@pytest.mark.parametrize(('size', 'expected'), [(None, 4.04), (272000, 4.04), (272001, 6.48)])
def test_long_threshold_uses_request_size_including_cached(size, expected):
    result = event('gpt-6.3-astra', 100000, 100000, 80000, provider='codex', catalog=catalog('gpt-6.3-astra'), request_input_tokens=size, include_cost_breakdown=True)
    assert result['cost_cached_usd'] == pytest.approx(expected)
    assert sum(result['_cost_split_usd']) == pytest.approx(expected)


def test_long_full_rate_breakdown_with_writes_and_fast():
    result = event('gpt-6.3-astra', 100000, 100000, 100000, provider='codex', catalog=catalog('gpt-6.3-astra'), request_input_tokens=300000, cache_write=200000, cache_write_5m=50000, cache_write_1h=50000, service_tier='fast', include_cost_breakdown=True)
    assert result['_cost_split_usd'] == pytest.approx((.16, 10.4, 3.2, 12.0))
    assert result['cost_cached_usd'] == pytest.approx(25.76)
    assert result['cost_uncached_usd'] == pytest.approx(24.8)
    assert result['savings_usd'] == pytest.approx(-.96)


@pytest.mark.parametrize(('tier', 'timestamp', 'factor'), [('default', None, 1), ('fast', None, 2), ('ultrafast', '2027-03-01T07:59:59Z', 3), ('ultrafast', '2027-03-01T08:00:00Z', 6)])
def test_long_stacks_tier_and_promotion(tier, timestamp, factor):
    result = event('gpt-6.2-sol', 200000, 100000, 100000, provider='codex', catalog=catalog('gpt-6.2-sol', PricingRates(2, .1, 10)), request_input_tokens=300000, service_tier=tier, timestamp=timestamp)
    assert result['cost_cached_usd'] == pytest.approx(2.32 * factor)


@pytest.mark.parametrize('model', ['gpt-5.5', 'gpt-5.4'])
def test_unsupported_long_fast_is_unpriced(model):
    result = event(model, 200000, 100000, 2000, provider='codex', catalog=catalog(model), request_input_tokens=300000, service_tier='fast')
    assert result['status'] == 'unpriced'
    assert result['cost_cached_usd'] is None


def test_other_provider_and_aggregate_remain_unchanged():
    c = catalog('gpt-6.3-astra')
    aggregate = calculate_cost_strict('gpt-6.3-astra', 300000, 0, 10000, provider='codex', catalog=c)
    non_codex = event('gpt-6.3-astra', 300000, 0, 10000, provider='openai', catalog=c, request_input_tokens=300000)
    assert aggregate['cost_cached_usd'] == pytest.approx(2.8)
    assert non_codex['cost_cached_usd'] == pytest.approx(2.8)


def test_context_rates_preserves_original_and_missing_optional_rates():
    from src.pricing import codex_context_rates
    original = PricingRates(2, .1, 10, cache_write=0)
    long_rates = codex_context_rates('gpt-6.2-sol', original, 272001)
    assert long_rates == PricingRates(4, .2, 15, cache_write=0)
    assert original == PricingRates(2, .1, 10, cache_write=0)
    assert codex_context_rates('unknown', original, 999999) is original


@pytest.mark.parametrize('model', [
    'gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.1-sol',
    'gpt-6.1-terra', 'gpt-6-astra', 'gpt-6-sol', 'gpt-6-luna',
    'gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna',
    'gpt-5.5', 'gpt-5.5-pro', 'gpt-5.4', 'gpt-5.4-pro',
])
def test_documented_models_apply_long_rates(model):
    c = catalog(model, PricingRates(2, .1, 10))
    result = event(model, 200000, 100000, 100000, provider='codex', catalog=c, request_input_tokens=300000)
    assert result['status'] == 'known'
    assert result['cost_cached_usd'] == pytest.approx(2.32)


def test_explicit_unknown_and_unsupported_ultrafast_remain_unpriced():
    for tier in ('unknown', 'ultrafast'):
        result = event('gpt-6-luna', 200000, 100000, 1000, provider='codex',
                       catalog=catalog('gpt-6-luna'), request_input_tokens=300000, service_tier=tier)
        assert result['status'] == 'unpriced'
        assert result['cost_cached_usd'] is None
