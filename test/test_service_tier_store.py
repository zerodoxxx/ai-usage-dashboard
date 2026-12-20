from datetime import datetime, timezone
import json

import pytest

from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.usage_store import read_usage_sessions, write_usage_sessions


def _session(provider, tier=None, response_id="response-1", revision=None):
    usage = TokenUsage(input_tokens=10, output_tokens=2)
    metadata = {} if tier is None else {"service_tier": tier}
    capture = {} if revision is None else {
        "capture_source_hash": "abc123",
        "capture_mtime_ns": revision,
        "capture_ctime_ns": revision,
        "capture_size": revision,
    }
    return UsageSession(
        id="session-1", tool=provider, provider=provider, model="gpt-6.3-astra",
        usage=usage, events=[UsageEvent(
            timestamp=datetime(2026, 12, 20, tzinfo=timezone.utc),
            model="gpt-6.3-astra", usage=usage, event_id=response_id, metadata=metadata,
        )], metadata=capture,
    )


@pytest.mark.parametrize("tier", ["priority", "fast", "default", "ultrafast", "unknown"])
def test_codex_tier_roundtrips_and_survives_unknown_replay(tmp_path, tier):
    path = tmp_path / "usage.db"
    write_usage_sessions("codex", [_session("codex", tier, revision=1)], path)
    assert read_usage_sessions("codex", path)[0].events[0].metadata["service_tier"] == tier
    write_usage_sessions("codex", [_session("codex", revision=2)], path)
    assert read_usage_sessions("codex", path)[0].events[0].metadata["service_tier"] == tier
    write_usage_sessions("codex", [_session("codex", "default", revision=3)], path)
    assert read_usage_sessions("codex", path)[0].events[0].metadata["service_tier"] == "default"
    write_usage_sessions("codex", [_session("codex", response_id="response-2", revision=4)], path)
    assert "service_tier" not in read_usage_sessions("codex", path)[0].events[0].metadata


@pytest.mark.parametrize("provider,tier", [
    ("codex", "bogus"), ("claude-code", "priority"),
    ("claude-code", "ultrafast"), ("claude-code", "unknown"),
])
def test_unsupported_tier_is_not_persisted(tmp_path, provider, tier):
    path = tmp_path / "usage.db"
    write_usage_sessions(provider, [_session(provider, tier)], path)
    assert "service_tier" not in read_usage_sessions(provider, path)[0].events[0].metadata


@pytest.mark.parametrize("field", ["input_tokens", "cached_input_tokens", "output_tokens",
                                   "cache_write_tokens", "cache_write_5m_tokens",
                                   "cache_write_1h_tokens", "reasoning_output_tokens", "total_tokens", "model"])
def test_unknown_replay_does_not_inherit_tier_after_event_changes(tmp_path, field):
    path = tmp_path / "usage.db"
    write_usage_sessions("codex", [_session("codex", "priority", revision=1)], path)
    updated = _session("codex", revision=2)
    event = updated.events[0]
    if field == "model":
        event.model = "gpt-6.1-terra"
    else:
        setattr(event.usage, field, getattr(event.usage, field) + 1)
    write_usage_sessions("codex", [updated], path)
    assert "service_tier" not in read_usage_sessions("codex", path)[0].events[0].metadata


def test_explicit_tier_invalidation_survives_unchanged_tokens(tmp_path):
    path = tmp_path / "usage.db"
    write_usage_sessions("codex", [_session("codex", "priority", revision=1)], path)
    updated = _session("codex", revision=2)
    updated.events[0].metadata["_clear_service_tier"] = True
    write_usage_sessions("codex", [updated], path)
    metadata = read_usage_sessions("codex", path)[0].events[0].metadata
    assert "service_tier" not in metadata
    assert "_clear_service_tier" not in metadata


def test_explicit_invalidation_overrides_an_incoming_tier(tmp_path):
    path = tmp_path / "usage.db"
    updated = _session("codex", "priority")
    updated.events[0].metadata["_clear_service_tier"] = True
    write_usage_sessions("codex", [updated], path)
    assert "service_tier" not in read_usage_sessions("codex", path)[0].events[0].metadata


def test_reconciled_rollout_does_not_restore_prior_tier(tmp_path):
    from src.parsers.codex import _capture_codex_session_for_capture

    path = tmp_path / "usage.db"
    rollout = tmp_path / "rollout.jsonl"
    def rec(kind, payload):
        return {"timestamp": "2026-12-20T12:00:00Z", "type": kind, "payload": payload}
    records = [
        rec("session_meta", {"id": "child"}),
        rec("event_msg", {"type": "thread_settings_applied", "thread_id": "child", "thread_settings": {"service_tier": "priority"}}),
        rec("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        rec("token_usage_record", {"thread_id": "child", "turn_id": "a", "response_id": "r1", "model": "gpt-6.3-astra", "usage": {"input_tokens": 10, "total_tokens": 10}}),
    ]
    rollout.write_text("".join(json.dumps(record) + "\n" for record in records))
    first, status = _capture_codex_session_for_capture(rollout, "child", codex_dir=tmp_path)
    assert status == "ok"
    write_usage_sessions("codex", [first], path)
    assert read_usage_sessions("codex", path)[0].events[0].metadata["service_tier"] == "priority"
    records.append(rec("token_usage_record", {"thread_id": "child", "turn_id": "a", "response_id": "r2", "model": "gpt-6.3-astra", "usage": {"input_tokens": 10, "total_tokens": 10}, "thread_token_usage": {"input_tokens": 100, "total_tokens": 100}}))
    rollout.write_text("".join(json.dumps(record) + "\n" for record in records))
    second, status = _capture_codex_session_for_capture(rollout, "child", codex_dir=tmp_path)
    assert status == "ok"
    write_usage_sessions("codex", [second], path)
    events = read_usage_sessions("codex", path)[0].events
    assert [event.usage.input_tokens for event in events] == [50, 50]
    assert all("service_tier" not in event.metadata for event in events)
