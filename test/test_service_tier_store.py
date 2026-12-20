from datetime import datetime, timezone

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


@pytest.mark.parametrize("tier", ["priority", "fast", "default"])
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


@pytest.mark.parametrize("provider,tier", [("codex", "bogus"), ("claude-code", "priority")])
def test_unsupported_tier_is_not_persisted(tmp_path, provider, tier):
    path = tmp_path / "usage.db"
    write_usage_sessions(provider, [_session(provider, tier)], path)
    assert "service_tier" not in read_usage_sessions(provider, path)[0].events[0].metadata
