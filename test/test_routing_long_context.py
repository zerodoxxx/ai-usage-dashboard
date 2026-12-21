import pytest

from src.parsers.routing_simulator import simulate_model_routing
from test_routing_task_costs import _session, _event, _aa_row, catalog


def test_routing_long_requests_and_residual(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    events = [
        _event('gpt-6.1-terra', uncached_input=100000, metadata={'service_tier': 'default', 'request_input_tokens': 100000}),
        _event('gpt-6.1-terra', uncached_input=300000, metadata={'service_tier': 'priority', 'request_input_tokens': 300000}),
    ]
    session = _session('codex', 'mixed-long', 'gpt-6.1-terra', uncached_input=400000, call_count=2, usage_events=events)
    rows = (_aa_row('GPT-6.1 Terra (High)', 1.), _aa_row('GPT-6.2 Sol (High)', 3.), _aa_row('Claude Opus 5.5 (High)', 4.))
    def sim(dest, task=True):
        return simulate_model_routing([session], source_model='gpt-6.1-terra', role='all', destination_model=dest, catalog=catalog, task_cost_rows=rows if task else ())
    for task in (False, True):
        identity = sim('gpt-6.1-terra', task)
        assert identity['baseline_cost_usd'] == pytest.approx(1.3)
        assert identity['simulated_cost_usd'] == pytest.approx(1.3)
        sol = sim('gpt-6.2-sol', task)
        assert sol['baseline_cost_usd'] == pytest.approx(1.3)
        assert sol['simulated_cost_usd'] == pytest.approx(3.9)
        claude = sim('Claude Opus 5.5', task)
        assert claude['simulated_cost_usd'] == pytest.approx(1.6)


def test_residual_and_missing_size_use_standard_rate(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    event = _event('gpt-6.1-terra', uncached_input=100000, metadata={'request_input_tokens': 100000})
    session = _session('codex', 'residual', 'gpt-6.1-terra', uncached_input=500000, call_count=2, usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all', destination_model='gpt-6.1-terra', catalog=catalog)
    assert result['baseline_cost_usd'] == pytest.approx(.5)


def test_long_fast_unsupported_destination_is_not_free(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    catalog.register('codex', 'gpt-5.5', {'uncached_input': 5., 'cached_input': .5, 'output': 30.})
    event = _event('gpt-6.1-terra', uncached_input=100000, cached_input=172001,
                   metadata={'request_input_tokens': 272001, 'service_tier': 'priority'})
    session = _session('codex', 'cached-long', 'gpt-6.1-terra', uncached_input=100000,
                       cached_input=172001, usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-5.5', catalog=catalog)
    assert result['ok'] is False
    assert 'unknown_price' in result['reasons']
    assert result['status'] == 'insufficient_input'


def test_reported_event_cost_remains_authoritative(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    event = _event('gpt-6.1-terra', uncached_input=300000, reported_cost_usd=9.,
                   metadata={'request_input_tokens': 300000})
    session = _session('codex', 'reported-long', 'gpt-6.1-terra', uncached_input=300000, usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-6.1-terra', catalog=catalog)
    assert result['baseline_cost_usd'] == pytest.approx(9.)


def test_task_estimate_weights_destination_long_rate_by_token_mix(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    event = _event('gpt-6.1-terra', uncached_input=300000, output=100000,
                   metadata={'request_input_tokens': 300000})
    session = _session('codex', 'long-output', 'gpt-6.1-terra', uncached_input=300000,
                       output=100000, usage_events=[event])
    rows = (_aa_row('GPT-6.1 Terra (High)', 1.), _aa_row('GPT-6.2 Sol (High)', 3.))
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-6.2-sol', catalog=catalog, task_cost_rows=rows)
    assert result['estimate']['method'] == 'task'
    assert result['baseline_cost_usd'] == pytest.approx(1.35)
    assert result['simulated_cost_usd'] == pytest.approx(4.05)


def test_unpriced_long_fast_source_is_excluded(catalog):
    catalog.register('codex', 'gpt-5.5', {'uncached_input': 5., 'cached_input': .5, 'output': 30.})
    event = _event('gpt-5.5', uncached_input=300000,
                   metadata={'request_input_tokens': 300000, 'service_tier': 'fast'})
    session = _session('codex', 'unpriced-long', 'gpt-5.5', uncached_input=300000, usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-5.5', role='all',
                                    destination_model='Claude Opus 5.5', catalog=catalog)
    assert result['ok'] is False
    assert 'unknown_source_price' in result['reasons']


@pytest.mark.parametrize('metadata', [
    {'request_input_tokens': 300000, 'synthetic': 'session-residual'},
    {'request_input_tokens': 300000, 'call_count': 2},
])
def test_synthetic_or_multiple_call_event_does_not_assume_context(catalog, metadata):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    event = _event('gpt-6.1-terra', uncached_input=300000, metadata=metadata)
    session = _session('codex', 'aggregate', 'gpt-6.1-terra', uncached_input=300000,
                       call_count=metadata.get('call_count', 1), usage_events=[event])
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-6.1-terra', catalog=catalog)
    assert result['baseline_cost_usd'] == pytest.approx(.3)


def test_unpriced_destination_partially_excludes_only_long_requests(catalog):
    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    catalog.register('codex', 'gpt-5.5', {'uncached_input': 5., 'cached_input': .5, 'output': 30.})
    events = [_event('gpt-6.1-terra', uncached_input=n,
                     metadata={'request_input_tokens': n, 'service_tier': 'priority'})
              for n in (100000, 300000)]
    session = _session('codex', 'partial', 'gpt-6.1-terra', uncached_input=400000,
                       call_count=2, usage_events=events)
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-5.5', catalog=catalog)
    assert result['ok'] is True
    assert result['status'] == 'partial'
    assert result['reasons'] == ['unknown_price']
    assert result['routed']['baseline_cost_usd'] == pytest.approx(.2)
    assert result['routed']['simulated_cost_usd'] == pytest.approx(1.25)


def test_unpriced_destination_excluded_from_capability_baseline(catalog, tmp_path):
    import json
    from src.parsers.capability_snapshot import load_snapshot
    from src.parsers.routing_capability import CapabilityRequest

    catalog.register('codex', 'gpt-6.1-terra', {'uncached_input': 1., 'cached_input': .05, 'output': 5.})
    catalog.register('codex', 'gpt-5.5', {'uncached_input': 5., 'cached_input': .5, 'output': 30.})
    path = tmp_path / 'snapshot.json'
    path.write_text(json.dumps(dict(date='2026-12-01', source='synthetic',
        versions=dict(intelligence='5.0.2', frontiercode='2.0', terminalbench='4.1'),
        units='percentage_points', rows=[dict(provider='openai', model=model, effort='high',
        intelligence=50, frontiercode=40, terminalbench=60, cost_per_task=cost)
        for model, cost in [('gpt-6.1-terra', 1), ('gpt-5.5', 5)]])))
    path.chmod(0o600)
    cap = CapabilityRequest(load_snapshot(path), 'high', 'high', 0.6)
    events = [_event('gpt-6.1-terra', uncached_input=n,
                     metadata={'request_input_tokens': n, 'service_tier': 'priority'})
              for n in (100000, 300000)]
    session = _session('codex', 'partial-cap', 'gpt-6.1-terra', uncached_input=400000,
                       call_count=2, usage_events=events)
    result = simulate_model_routing([session], source_model='gpt-6.1-terra', role='all',
                                    destination_model='gpt-5.5', catalog=catalog, capability=cap)
    assert result['status'] == 'partial'
    assert result['assessment']['baseline_cost_usd'] == pytest.approx(.2)
    assert result['assessment']['coverage']['excluded'] is True
