"""The landing reader can prepare sessions without pricing their calls twice."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from src.parsers import aggregator as ag
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.pricing import _event_tariff
from src.usage_store import read_usage_sessions, write_usage_sessions


@pytest.mark.parametrize("provider,models", [
    ("codex", ("gpt-6-luna", "gpt-6-sol")),
    ("claude-code", ("claude-sonnet-4-5", "claude-sonnet-4-5")),
])
def test_materialized_session_matches_store_reader(provider, models):
    from src.parsers.landing_sessions import materialize

    start = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    events = [
        UsageEvent(timestamp=start + timedelta(minutes=i), model=model,
                   usage=TokenUsage(input_tokens=1000 + i, cached_input_tokens=600, output_tokens=100,
                                    reasoning_output_tokens=30),
                   metadata={"tps_trustworthy": True, "tps_duration_seconds": 5,
                             "tps_output_tokens": 100, "ttft_seconds": 0.4, "ttft_kind": "turn",
                             **({"service_tier": "priority", "request_input_tokens": 1000 + i}
                                if provider == "codex" else {})},
                   event_id=f"response-{i}")
        for i, model in enumerate(models)
    ]
    session = UsageSession(id="example", tool=provider, model=models[0], title="sample",
                           created_at=start - timedelta(hours=1), activity_at=start + timedelta(hours=1),
                           usage=TokenUsage(input_tokens=2001, cached_input_tokens=1200, output_tokens=200,
                                            reasoning_output_tokens=60), events=events, call_count=2,
                           metadata={"token_source": "reported", "estimated": False})
    write_usage_sessions(provider, [session])
    stored, = read_usage_sessions(provider)
    stored.provider = "claude" if provider == "claude-code" else provider
    header = deepcopy(stored)
    header.events = []
    calls = []
    for e in stored.events:
        provider_hint = ag._model_provider(e.model, stored.provider)
        tariff = _event_tariff(e.model, provider_hint, e.metadata.get("service_tier"),
                               e.metadata.get("request_input_tokens"), e.timestamp)
        assert tariff is not None
        u = e.usage
        cost, base, savings, split = tariff.charge(u.uncached_input_tokens, u.cached_input_tokens,
                                                   u.output_tokens, u.cache_write_tokens,
                                                   u.cache_write_5m_tokens, u.cache_write_1h_tokens)
        calls.append((e.model, e.timestamp.isoformat(), u.uncached_input_tokens, u.cached_input_tokens,
                      u.output_tokens, u.reasoning_output_tokens, u.cache_write_tokens,
                      u.cache_write_5m_tokens, u.cache_write_1h_tokens, e.metadata, cost, base, savings, split))

    original_sort = ag.session_sort_key(stored)
    ag._merge_usage_sessions([stored])
    used = frozenset(ag._session_used_models(stored))
    expected = ag._serialize_extracted_session(stored)
    actual, actual_used, actual_sort = materialize(header, calls)
    assert actual_sort == original_sort
    assert actual_used == used
    assert list(actual) == list(expected)
    assert list(actual["usage_events"]) == list(expected["usage_events"])
    assert {k: v for k, v in actual.items() if k != "usage_events"} == {
        k: v for k, v in expected.items() if k != "usage_events"
    }
    now = start + timedelta(days=2)
    for time_range in ("all", "month", "7d"):
        assert ag._filter_usage_data({"tool": "all", "sessions": [actual]}, time_range, now=now) == (
            ag._filter_usage_data({"tool": "all", "sessions": [expected]}, time_range, now=now)
        )


def test_incomplete_session_falls_back():
    from src.parsers.landing_sessions import materialize

    session = UsageSession(id="incomplete", tool="codex", model="gpt-6-luna", call_count=2,
                           usage=TokenUsage(input_tokens=200, output_tokens=10))
    assert materialize(session, []) is None

    call = ("gpt-6-luna", "2026-12-12T12:00:00+00:00", 200, 0, 10, 0, 0, 0, 0,
            {}, 0.01, 0.01, 0.0, (0.0, 0.0, 0.01, 0.0))
    session.call_count = 1
    session.usage = TokenUsage()
    assert materialize(session, [call]) is None
