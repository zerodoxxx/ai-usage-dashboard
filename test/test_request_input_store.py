import pytest

from src.parsers.compact_events import CompactUsageEvents
from src.usage_store import read_usage_sessions, write_usage_sessions
from test_service_tier_store import _session


def test_request_input_roundtrip_and_replay(tmp_path):
    path = tmp_path / 'usage.db'
    first = _session('codex', response_id='resp_one', revision=1)
    first.events[0].metadata['request_input_tokens'] = 300001
    write_usage_sessions('codex', [first], path)
    assert read_usage_sessions('codex', path)[0].events[0].metadata['request_input_tokens'] == 300001
    second = _session('codex', response_id='resp_one', revision=2)
    second.events[0].usage.input_tokens = 400000
    write_usage_sessions('codex', [second], path)
    assert read_usage_sessions('codex', path)[0].events[0].metadata['request_input_tokens'] == 300001


def test_historical_inference_only_real_response(tmp_path):
    path = tmp_path / 'usage.db'
    event = _session('codex', response_id='resp_historic')
    write_usage_sessions('codex', [event], path)
    assert read_usage_sessions('codex', path)[0].events[0].metadata['request_input_tokens'] == 10
    event = _session('codex', response_id='sha256:synthetic')
    write_usage_sessions('codex', [event], path)
    assert 'request_input_tokens' not in read_usage_sessions('codex', path)[0].events[0].metadata


@pytest.mark.parametrize('value', [0, 10, 300001, None])
def test_compact_request_size_survives_cache(value):
    metadata = {} if value is None else {'request_input_tokens': value}
    packed = CompactUsageEvents.pack([({'input_tokens': 10, 'metadata': metadata}, 1, None, None)], fallback_time=None)
    restored = CompactUsageEvents._from_cache_state(packed._cache_state(None, None), None, None)
    for event in (packed[0], restored[0]):
        assert event.get('metadata', {}).get('request_input_tokens') == value


def test_historical_response_inference_excludes_summary_and_multiple_calls(tmp_path):
    path = tmp_path / 'usage.db'
    session = _session('codex', response_id='resp_summary')
    session.metadata['capture_quality'] = 'state-summary'
    write_usage_sessions('codex', [session], path)
    assert 'request_input_tokens' not in read_usage_sessions('codex', path)[0].events[0].metadata
    path2 = tmp_path / 'usage2.db'
    session = _session('codex', response_id='resp_multiple')
    session.events[0].metadata['call_count'] = 2
    write_usage_sessions('codex', [session], path2)
    assert 'request_input_tokens' not in read_usage_sessions('codex', path2)[0].events[0].metadata


@pytest.mark.parametrize('bad', [-1, True, '123', 1.5])
def test_invalid_request_sizes_not_stored(tmp_path, bad):
    path = tmp_path / 'usage.db'
    session = _session('codex', response_id='sha256:synthetic')
    session.events[0].metadata['request_input_tokens'] = bad
    write_usage_sessions('codex', [session], path)
    assert 'request_input_tokens' not in read_usage_sessions('codex', path)[0].events[0].metadata


def test_restart_cache_rejects_previous_integer_layout():
    from array import array
    from base64 import b64decode, b64encode
    packed = CompactUsageEvents.pack([({}, 1, None, None)], fallback_time=None)._cache_state(None, None)
    ints = array('q')
    ints.frombytes(b64decode(packed['ints']))
    del ints[-2]
    packed['ints'] = b64encode(ints.tobytes()).decode('ascii')
    with pytest.raises(ValueError):
        CompactUsageEvents._from_cache_state(packed, None, None)


def test_request_size_is_codex_only(tmp_path):
    path = tmp_path / 'usage.db'
    session = _session('claude-code', response_id='resp_claude')
    session.events[0].metadata['request_input_tokens'] = 300001
    write_usage_sessions('claude-code', [session], path)
    assert 'request_input_tokens' not in read_usage_sessions('claude-code', path)[0].events[0].metadata


@pytest.mark.parametrize('bad_metadata', [{'synthetic': 'session-residual'}, {'call_count': 2}])
def test_synthetic_and_multiple_calls_ignore_supplied_and_prior_sizes(tmp_path, bad_metadata):
    path = tmp_path / 'usage.db'
    first = _session('codex', response_id='resp_one', revision=1)
    first.events[0].metadata['request_input_tokens'] = 300001
    write_usage_sessions('codex', [first], path)
    second = _session('codex', response_id='resp_one', revision=2)
    second.events[0].metadata.update(bad_metadata)
    second.events[0].metadata['request_input_tokens'] = 400001
    write_usage_sessions('codex', [second], path)
    assert 'request_input_tokens' not in read_usage_sessions('codex', path)[0].events[0].metadata


@pytest.mark.parametrize('bad_metadata,call_count', [({'synthetic': 'session-residual'}, 1), ({'call_count': 2}, 2)])
def test_compact_synthetic_and_multiple_calls_ignore_supplied_size(bad_metadata, call_count):
    metadata = {**bad_metadata, 'request_input_tokens': 400001}
    packed = CompactUsageEvents.pack([({'input_tokens': 400001, 'metadata': metadata}, call_count, None, None)], fallback_time=None)
    restored = CompactUsageEvents._from_cache_state(packed._cache_state(None, None), None, None)
    for event in (packed[0], restored[0]):
        assert 'request_input_tokens' not in event.get('metadata', {})


def test_read_discards_preexisting_size_from_state_summary(tmp_path):
    import sqlite3
    path = tmp_path / 'usage.db'
    session = _session('codex', response_id='resp_summary')
    session.metadata['capture_quality'] = 'state-summary'
    session.events[0].metadata['request_input_tokens'] = 300001
    write_usage_sessions('codex', [session], path)
    with sqlite3.connect(path) as db:
        db.execute("update token_events set metadata_json=?", ('{"request_input_tokens":300001}',))
    assert 'request_input_tokens' not in read_usage_sessions('codex', path)[0].events[0].metadata
