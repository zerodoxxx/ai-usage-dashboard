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
    standard = calculate_cost_strict('gpt-5.5', 1000000, 0, 0, provider='codex')
    fast = calculate_cost_strict('gpt-5.5', 1000000, 0, 0, provider='codex', service_tier='priority')
    assert fast['cost_cached_usd'] == standard['cost_cached_usd']
