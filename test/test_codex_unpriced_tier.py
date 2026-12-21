from copy import deepcopy
from datetime import timedelta
import pytest

from src.parsers.aggregator import _build_usage_data, _filter_sessions_between, _serialize_extracted_session
from src.parsers.compact_events import CompactUsageEvents
from src.pricing import PRICING_CATALOG
from test_store_read_path import _make_session


def make_usage(tiers):
    session = _make_session('codex', 'tiers', 'tiers', 'gpt-6-luna', input_tokens=len(tiers)*1000000, cached_tokens=0, output_tokens=0)
    first = session.events[0]
    session.usage = deepcopy(session.usage)
    first.usage.input_tokens = first.usage.total_tokens = 1000000
    session.events = []
    for tier in tiers:
        event = deepcopy(first)
        event.metadata['service_tier'] = tier
        session.events.append(event)
    session.call_count = len(tiers)
    return session


@pytest.mark.parametrize('tier', ['unknown', 'ultrafast'])
def test_unknown_only_unpriced(tier):
    serialized = _serialize_extracted_session(make_usage([tier]))
    data = _build_usage_data([serialized], 'codex')
    assert data['summary']['total_tokens'] == 1000000
    assert data['summary']['cost_cached_usd'] == 0
    assert data['summary']['unpriced_model_count'] == 1
    assert data['models'][0]['pricing_status'] == 'unpriced'
    assert data['models'][0]['cost_available'] is False
    assert serialized['cost_available'] is False
    assert serialized['pricing_status'] == 'unpriced'


def test_mixed_unpriced_and_standard_have_only_standard_cost():
    serialized = _serialize_extracted_session(make_usage(['default', 'unknown']))
    data = _build_usage_data([serialized], 'codex')
    assert data['summary']['total_tokens'] == 2000000
    assert data['summary']['cost_cached_usd'] == pytest.approx(.1)
    assert data['summary']['unpriced_model_count'] == 1
    assert data['models'][0]['pricing_status'] == 'mixed'
    assert data['models'][0]['cost_available'] is False
    assert serialized['cost_available'] is False
    assert serialized['pricing_status'] == 'mixed'


def test_compact_cache_roundtrip_and_window_keep_unpriced_status():
    session = make_usage(['default', 'unknown'])
    session.events[1].timestamp += timedelta(days=1)
    serialized = _serialize_extracted_session(session)
    events = serialized['usage_events']
    assert isinstance(events, CompactUsageEvents)
    warm = dict(serialized)
    warm['usage_events'] = CompactUsageEvents._from_cache_state(
        events._cache_state(PRICING_CATALOG, PRICING_CATALOG.version), PRICING_CATALOG, PRICING_CATALOG.version
    )
    for candidate in (serialized, warm):
        data = _build_usage_data([candidate], 'codex')
        assert data['summary']['cost_cached_usd'] == pytest.approx(.1)
        assert data['summary']['unpriced_model_count'] == 1
        assert data['models'][0]['pricing_status'] == 'mixed'


def test_reported_cost_remains_authoritative_with_unknown_tier():
    session = _make_session('codex', 'reported', 'reported', 'gpt-6-luna',
        input_tokens=1000000, cached_tokens=0, output_tokens=0, reported_cost=.4)
    session.events[0].metadata['service_tier'] = 'unknown'
    data = _build_usage_data([_serialize_extracted_session(session)], 'codex')
    assert data['summary']['cost_cached_usd'] == pytest.approx(.4)
    assert data['summary']['unpriced_model_count'] == 0


def test_filtered_window_only_counts_unpriced_event():
    session = make_usage(['default', 'unknown'])
    session.events[1].timestamp += timedelta(days=1)
    serialized = _serialize_extracted_session(session)
    timestamp = session.events[1].timestamp
    selected = _filter_sessions_between([serialized], timestamp - timedelta(seconds=1),
                                         timestamp + timedelta(seconds=1), include_end=True)
    data = _build_usage_data(selected, 'codex')
    assert data['summary']['total_tokens'] == 1000000
    assert data['summary']['cost_cached_usd'] == 0
    assert data['summary']['unpriced_model_count'] == 1


def test_other_models_remain_priced():
    unknown = _serialize_extracted_session(make_usage(['unknown']))
    other = _make_session('codex', 'other', 'other', 'gpt-6-sol',
        input_tokens=1000000, cached_tokens=0, output_tokens=0)
    data = _build_usage_data([unknown, _serialize_extracted_session(other)], 'codex')
    assert data['summary']['total_tokens'] == 2000000
    assert data['summary']['cost_cached_usd'] == pytest.approx(2)
    assert data['summary']['unpriced_model_count'] == 1
