import pytest

from src.parsers.aggregator import _event_cost
from src.parsers.compact_events import CompactUsageEvents
from src.pricing import calculate_cost_strict


def test_codex_fast_pricing_and_breakdown():
    standard = calculate_cost_strict('gpt-6-luna', 1000000, 1000000, 1000000, provider='codex', include_cost_breakdown=True)
    fast = calculate_cost_strict('gpt-6-luna', 1000000, 1000000, 1000000, provider='codex', service_tier='priority', include_cost_breakdown=True)
    for key in ('cost_cached_usd', 'cost_uncached_usd', 'savings_usd'):
        assert fast[key] == pytest.approx(standard[key] * 2)
    assert fast['_cost_split_usd'] == pytest.approx(tuple(value * 2 for value in standard['_cost_split_usd']))
    assert calculate_cost_strict('gpt-6-luna', 1000000, 0, 0, provider='codex', service_tier='default')['cost_cached_usd'] == pytest.approx(0.1)
    assert calculate_cost_strict('gpt-6-luna', 1000000, 0, 0, provider='openai', service_tier='fast')['cost_cached_usd'] == pytest.approx(0.1)


def test_compact_roundtrip_preserves_tier_and_reprices():
    session = {'provider': 'codex', 'model': 'gpt-6-luna'}
    rows = [{'model': 'gpt-6-luna', 'uncached_input_tokens': 1000000, 'metadata': {'service_tier': tier}} for tier in ('priority', 'default')]
    compact = CompactUsageEvents.pack(((row, 1, None, None) for row in rows), fallback_time=None)
    cold = list(compact)
    assert [row['metadata']['service_tier'] for row in cold] == ['priority', 'default']
    warm = list(CompactUsageEvents._from_cache_state(compact._cache_state(None, None), None, None))
    for events in (rows, cold, warm):
        assert sum(_event_cost(session, event, 1000000, 0, 0)['cost_cached_usd'] for event in events) == pytest.approx(0.3)


def test_mixed_session_reprices_totals_and_memos():
    from copy import deepcopy
    from src.parsers.aggregator import _serialize_extracted_session
    from test_store_read_path import _make_session

    session = _make_session('codex', 'mixed', 'mixed', 'gpt-6-luna', input_tokens=2000000, cached_tokens=0, output_tokens=0)
    first = session.events[0]
    first.usage.input_tokens = 1000000
    first.usage.total_tokens = 1000000
    first.metadata['service_tier'] = 'priority'
    second = deepcopy(first)
    second.metadata['service_tier'] = 'default'
    session.events = [first, second]
    session.call_count = 2
    serialized = _serialize_extracted_session(session)
    assert serialized['cost_cached_usd'] == pytest.approx(0.3)
    assert sum(_event_cost(serialized, event, 1000000, 0, 0)['cost_cached_usd'] for event in serialized['usage_events']) == pytest.approx(0.3)


@pytest.mark.parametrize(('model', 'rate'), [('gpt-6.3-astra', 8.0), ('gpt-6.1-terra', 1.0)])
def test_fast_models_have_offline_rates(model, rate):
    from src.pricing import MODEL_PRICING, PricingCatalog, PricingRates

    assert MODEL_PRICING[model]["uncached_input"] == rate
    catalog = PricingCatalog()
    catalog.register('openai', model, PricingRates(rate, rate / 20, rate * 5))
    standard = calculate_cost_strict(model, 1000000, 0, 0, provider='codex', catalog=catalog)
    fast = calculate_cost_strict(model, 1000000, 0, 0, provider='codex', catalog=catalog, service_tier='fast')
    assert standard['cost_cached_usd'] == pytest.approx(rate)
    assert fast['cost_cached_usd'] == pytest.approx(rate * 2)


def test_unverified_model_retains_standard_rate():
    standard = calculate_cost_strict('gpt-4o-mini', 1000000, 0, 0, provider='codex')
    fast = calculate_cost_strict('gpt-4o-mini', 1000000, 0, 0, provider='codex', service_tier='priority')
    assert fast['cost_cached_usd'] == standard['cost_cached_usd']


@pytest.mark.parametrize(('model', 'rates'), [
    ('gpt-6.3-astra', (8, .4, 40)), ('gpt-6.1-terra', (1, .05, 5)),
    ('gpt-6-astra', (10, 1, 50)), ('gpt-6-sol', (2, .2, 10)),
    ('gpt-6.1-sol', (2, .1, 10)), ('gpt-6.2-sol', (2, .1, 10)),
    ('gpt-6-luna', (.1, .01, .5)),
])
def test_supported_fast_model_rates(model, rates):
    from src.pricing import MODEL_PRICING, PricingCatalog, PricingRates

    assert tuple(MODEL_PRICING[model][key] for key in ('uncached_input', 'cached_input', 'output')) == rates
    catalog = PricingCatalog()
    catalog.register('openai', model, PricingRates(*rates))
    for index, rate in enumerate(rates):
        tokens = [0, 0, 0]
        tokens[index] = 1000000
        standard = calculate_cost_strict(model, *tokens, provider='codex', catalog=catalog)
        fast = calculate_cost_strict(model, *tokens, provider='codex', catalog=catalog, service_tier='fast')
        assert standard['cost_cached_usd'] == pytest.approx(rate)
        assert fast['cost_cached_usd'] == pytest.approx(2 * rate)

@pytest.mark.parametrize(('model', 'timestamp', 'factor'), [
    ('gpt-6.2-sol', '2027-03-01T07:59:59Z', 3),
    ('gpt-6.2-sol', '2027-03-01T08:00:00Z', 6),
    ('gpt-6.2-astra', '2027-03-01T07:59:59Z', 3),
    ('gpt-6.2-astra', '2027-03-01T08:00:00Z', 6),
    ('gpt-6-astra', '2026-12-01T00:00:00Z', 6),
    ('gpt-6.1-sol', '2026-12-01T00:00:00Z', 6),
])
def test_ultrafast_rate_and_pacific_cutover(model, timestamp, factor):
    from src.pricing import PricingCatalog, PricingRates
    catalog = PricingCatalog()
    catalog.register('openai', model, PricingRates(2, .1, 10))
    standard = calculate_cost_strict(model, 1000000, 1000000, 1000000, provider='codex', catalog=catalog)
    ultra = calculate_cost_strict(model, 1000000, 1000000, 1000000, provider='codex', catalog=catalog, service_tier='ultrafast', timestamp=timestamp, include_cost_breakdown=True)
    assert ultra['cost_cached_usd'] == pytest.approx(standard['cost_cached_usd'] * factor)
    assert sum(ultra['_cost_split_usd']) == pytest.approx(ultra['cost_cached_usd'])

@pytest.mark.parametrize('tier', ['unknown', 'ultrafast'])
def test_unpriced_unknown_or_unsupported_ultrafast(tier):
    result = calculate_cost_strict('gpt-6-luna', 100, 50, 10, provider='codex', service_tier=tier)
    assert result['status'] == 'unpriced'
    assert result['cost_cached_usd'] is None
    assert result['priced'] is False
    assert calculate_cost_strict('gpt-6-luna', 100, 50, 10, provider='openai', service_tier=tier)['status'] == 'known'


def test_current_flagship_fallback_and_tier_rates():
    from src.pricing import MODEL_PRICING, codex_tier_multiplier
    assert MODEL_PRICING['gpt-5.6-sol'] == {'uncached_input': 5., 'cached_input': .5, 'output': 30.}
    assert MODEL_PRICING['gpt-6.2-astra'] == {'uncached_input': 8., 'cached_input': .4, 'output': 40.}
    assert codex_tier_multiplier('gpt-5.6-sol', 'priority') == 2
    assert codex_tier_multiplier('gpt-6.2-astra', 'fast') == 2
    assert codex_tier_multiplier('gpt-6.2-sol', 'ultrafast', 'invalid') is None


@pytest.mark.parametrize(('model', 'factor'), [
    ('gpt-5.5', 2.5), ('gpt-5.6-sol', 2), ('gpt-5.6-terra', 2), ('gpt-5.6-luna', 2),
])
def test_prior_generation_fast_pricing(model, factor):
    from src.pricing import PricingCatalog, PricingRates
    catalog = PricingCatalog()
    catalog.register('openai', model, PricingRates(4, .4, 20))
    standard = calculate_cost_strict(model, 1_000_000, 1_000_000, 1_000_000, provider='codex', catalog=catalog)
    fast = calculate_cost_strict(model, 1_000_000, 1_000_000, 1_000_000, provider='codex', catalog=catalog, service_tier='priority')
    assert fast['cost_cached_usd'] == pytest.approx(standard['cost_cached_usd'] * factor)
