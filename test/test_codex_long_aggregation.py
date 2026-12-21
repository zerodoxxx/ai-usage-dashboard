from copy import deepcopy
from datetime import timedelta

import pytest

from src.parsers.aggregator import _build_usage_data, _filter_sessions_between, _serialize_extracted_session
from src.parsers.compact_events import CompactUsageEvents
from src.pricing import PRICING_CATALOG
from test_store_read_path import _make_session


def session_for_sizes(sizes, *, tier='default', model='gpt-6-luna'):
    total = sum(size for size, _ in sizes)
    session = _make_session('codex', 'long', 'long', model, input_tokens=total, cached_tokens=0, output_tokens=0)
    template = session.events[0]
    session.events = []
    for size, recorded in sizes:
        event = deepcopy(template)
        event.usage.input_tokens = event.usage.total_tokens = size
        event.metadata['service_tier'] = tier
        if recorded is not None:
            event.metadata['request_input_tokens'] = recorded
        session.events.append(event)
    session.call_count = len(sizes)
    return session


def test_individual_context_and_aggregate_fallback():
    for sizes, expected in [
        ([(136001, 136001), (136001, 136001)], .0272002),
        ([(272000, 272000)], .0272),
        ([(272001, 272001)], .0544002),
        ([(300000, None)], .03),
    ]:
        serialized = _serialize_extracted_session(session_for_sizes(sizes))
        assert _build_usage_data([serialized], 'codex')['summary']['cost_cached_usd'] == pytest.approx(expected, abs=1e-6)


def test_fast_long_request_cached_cost_and_warm_cache():
    session = session_for_sizes([(300000, 300000)], tier='priority')
    event = session.events[0]
    event.usage.cached_input_tokens = 250000
    session.usage.cached_input_tokens = 250000
    serialized = _serialize_extracted_session(session)
    events = serialized['usage_events']
    warm = dict(serialized)
    warm['usage_events'] = CompactUsageEvents._from_cache_state(
        events._cache_state(PRICING_CATALOG, PRICING_CATALOG.version), PRICING_CATALOG, PRICING_CATALOG.version)
    for candidate in (serialized, warm):
        assert _build_usage_data([candidate], 'codex')['summary']['cost_cached_usd'] == pytest.approx(.03)
        timestamp = session.events[0].timestamp
        selected = _filter_sessions_between([candidate], timestamp - timedelta(seconds=1), timestamp + timedelta(seconds=1), include_end=True)
        assert _build_usage_data(selected, 'codex')['summary']['cost_cached_usd'] == pytest.approx(.03)


def test_unavailable_fast_long_and_known_subtotal():
    session = session_for_sizes([(300000, 300000), (100000, 100000)], tier='priority', model='gpt-5.5')
    serialized = _serialize_extracted_session(session)
    data = _build_usage_data([serialized], 'codex')
    assert data['summary']['unpriced_model_count'] == 1
    assert data['summary']['cost_cached_usd'] == pytest.approx(1.25)
    assert data['models'][0]['pricing_status'] == 'mixed'


def test_mixed_reported_and_estimated_model_classification():
    reported = _make_session('claude-code', 'reported', 'reported', 'gpt-6-luna', input_tokens=100, cached_tokens=0, output_tokens=0, reported_cost=.4)
    estimated = _make_session('claude-code', 'estimated', 'estimated', 'gpt-6-luna', input_tokens=100, cached_tokens=0, output_tokens=0)
    data = _build_usage_data([_serialize_extracted_session(reported), _serialize_extracted_session(estimated)], 'claude-code')
    assert data['models'][0]['pricing_status'] == 'mixed'
    assert data['models'][0]['cost_source'] == 'mixed'


def test_synthetic_aggregate_never_triggers_context_pricing():
    session = session_for_sizes([(300000, 300000)])
    session.events[0].metadata['synthetic'] = 'session-residual'
    assert _build_usage_data([_serialize_extracted_session(session)], 'codex')['summary']['cost_cached_usd'] == pytest.approx(.03)


def test_long_context_comparison_uses_long_rate_for_empty_cache_bucket():
    from src.parsers.aggregator import _aggregate_models, _sum_comparison_metrics
    from src.parsers.spend_decomposition import decompose_spend

    previous = session_for_sizes([(800000, 800000)], model='gpt-6.1-terra')
    current = session_for_sizes([(800000, 800000)], model='gpt-6.1-terra')
    current.events[0].usage.cached_input_tokens = 600000
    current.usage.cached_input_tokens = 600000
    p, c = (_serialize_extracted_session(s) for s in (previous, current))
    result = decompose_spend(_sum_comparison_metrics([p]), _sum_comparison_metrics([c]),
        _aggregate_models([p], 'codex', include_tier_details=True),
        _aggregate_models([c], 'codex', include_tier_details=True))
    assert result['components']['caching'] == pytest.approx(-1.14)
    assert result['components']['other'] == pytest.approx(0)


def test_multi_call_event_is_not_priced_as_one_long_request():
    session = session_for_sizes([(300000, 300000)])
    session.events[0].metadata['call_count'] = 2
    session.call_count = 2
    serialized = _serialize_extracted_session(session)
    data = _build_usage_data([serialized], 'codex')
    assert data['summary']['cost_cached_usd'] == pytest.approx(.03)


def test_multi_call_neutral_comparison_rate_stays_standard():
    from src.parsers.aggregator import _aggregate_models

    session = session_for_sizes([(300000, 300000)])
    session.events[0].metadata['call_count'] = 2
    session.call_count = 2
    serialized = _serialize_extracted_session(session)
    (row,) = _aggregate_models([serialized], 'codex', include_tier_details=True)
    details = row['_codex_rate_details']
    assert details['neutral'][0] / details['weight'] == pytest.approx(.1 / 1_000_000)
    assert details['neutral'][1] / details['weight'] == pytest.approx(.01 / 1_000_000)


@pytest.mark.parametrize('invalid', [-1, True, '300000'])
def test_invalid_recorded_size_stays_standard(invalid):
    session = session_for_sizes([(300000, invalid)])
    data = _build_usage_data([_serialize_extracted_session(session)], 'codex')
    assert data['summary']['cost_cached_usd'] == pytest.approx(.03)
