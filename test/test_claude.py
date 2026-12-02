"""Focused tests for Claude Code transcript extraction."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.parsers.aggregator import get_tool_usage
from src.parsers.claude import ClaudeCodeSource
from tests_support import legacy_file_source_registry


def _ttft_timestamp(seconds: float) -> str:
    return (datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _api_request() -> dict:
    return {"type": "api-request", "id": "request-1", "timestamp": _ttft_timestamp(0)}


def _assistant_block(seconds: float, block_type: str, **fields) -> dict:
    return {
        "type": "assistant",
        "timestamp": _ttft_timestamp(seconds),
        "requestRef": "request-1",
        "requestId": "provider-request",
        "parentUuid": "user-1",
        "message": {
            "id": "response-1",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": block_type}],
            "usage": {"input_tokens": 10, "output_tokens": 0},
        },
        **fields,
    }


def _response_metadata(path: Path, records: list[dict]) -> dict:
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    (session,) = ClaudeCodeSource().extract_sessions(path)
    (event,) = session.events
    return event.metadata


def test_claude_derives_ttft_from_first_thinking_block_and_preserves_tps(tmp_path: Path) -> None:
    user = {"type": "user", "uuid": "user-1", "timestamp": _ttft_timestamp(-1)}
    thinking = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    text = _assistant_block(5, "text")
    text["message"].update(stop_reason="end_turn", usage={"input_tokens": 10, "output_tokens": 20})
    legacy = _response_metadata(tmp_path / "legacy.jsonl", [user, thinking, text])
    assert legacy == {
        "cache_write_tokens": 0,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "tps_duration_seconds": 6.0,
        "tps_output_tokens": 20,
        "tps_trustworthy": True,
    }

    assert _response_metadata(tmp_path / "session.jsonl", [user, _api_request(), thinking, text]) == {
        **legacy,
        "ttft_seconds": 2.0,
        "ttft_kind": "derived",
    }


def test_claude_derives_ttft_from_first_tool_block_without_tps_evidence(tmp_path: Path) -> None:
    tool = _assistant_block(3.5, "tool_use", toolInputStreamMs=1_250)
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), tool])

    assert metadata["ttft_seconds"] == 2.25
    assert metadata["ttft_kind"] == "derived"
    assert metadata["tps_duration_seconds"] is None
    assert metadata["tps_output_tokens"] == 0
    assert metadata["tps_trustworthy"] is False


@pytest.mark.parametrize("first_block", [
    _assistant_block(3, "text", thinkingDurationMs=1_000),
    _assistant_block(3, "thinking", thinkingDurationMs=1_000, requestRef=""),
    _assistant_block(3, "thinking", thinkingDurationMs=1_000, requestRef="unknown"),
    _assistant_block(3, "tool_use", thinkingDurationMs=1_000),
], ids=["text-first", "empty-reference", "unknown-reference", "missing-tool-duration"])
def test_claude_requires_timing_evidence_on_first_block(tmp_path: Path, first_block: dict) -> None:
    first_block = {**first_block, "message": dict(first_block["message"])}
    first_block["message"].pop("usage")
    later_block = _assistant_block(5, "thinking", thinkingDurationMs=1_000)
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), first_block, later_block])

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


def test_claude_does_not_join_on_request_id(tmp_path: Path) -> None:
    block = _assistant_block(3, "thinking", thinkingDurationMs=1_000, requestId="request-1")
    block.pop("requestRef")
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), block])

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


@pytest.mark.parametrize("seconds,duration_ms", [
    (1, 1_000), (0.5, 1_000), (302, 1_000), (3, 0), (3, True), (3, "1000"), (3, float("inf")),
], ids=["zero", "negative", "over-limit", "zero-duration", "bool", "string", "infinite"])
def test_claude_rejects_invalid_ttft(tmp_path: Path, seconds: float, duration_ms: object) -> None:
    block = _assistant_block(seconds, "thinking", thinkingDurationMs=duration_ms)
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), block])

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


@pytest.mark.parametrize("error_kind", ["retry", "response-error", "later-error-block"])
def test_claude_omits_ttft_when_api_errors_affect_response(tmp_path: Path, error_kind: str) -> None:
    thinking = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    records = [_api_request(), thinking]
    if error_kind == "retry":
        records.insert(1, {"type": "system", "subtype": "api_error", "timestamp": _ttft_timestamp(1)})
    elif error_kind == "response-error":
        thinking["isApiErrorMessage"] = True
    else:
        records.append(_assistant_block(5, "text", isApiErrorMessage=True))

    metadata = _response_metadata(tmp_path / "session.jsonl", records)

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


@pytest.mark.parametrize("duplicate_after_response", [False, True])
def test_claude_requires_unique_request_id(tmp_path: Path, duplicate_after_response: bool) -> None:
    block = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    records = [_api_request(), block]
    records.insert(2 if duplicate_after_response else 1, _api_request())

    metadata = _response_metadata(tmp_path / "session.jsonl", records)

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


@pytest.mark.parametrize("earlier_ref", ["request-1", "unrelated"])
def test_claude_checks_intervening_assistant_request_ref(tmp_path: Path, earlier_ref: str) -> None:
    earlier = _assistant_block(1, "text", requestRef=earlier_ref)
    earlier["message"]["id"] = "earlier-response"
    earlier["message"].pop("usage")
    block = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), earlier, block])

    if earlier_ref == "request-1":
        assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)
    else:
        assert metadata["ttft_seconds"] == 2.0
        assert metadata["ttft_kind"] == "derived"


def test_claude_drops_ttft_when_a_later_response_shares_the_request(tmp_path: Path) -> None:
    block = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    later = _assistant_block(6, "text")
    later["message"]["id"] = "later-response"
    later["message"].pop("usage")
    metadata = _response_metadata(tmp_path / "session.jsonl", [_api_request(), block, later])

    assert {"ttft_seconds", "ttft_kind"}.isdisjoint(metadata)


def test_claude_ignores_api_errors_outside_request_to_first_block(tmp_path: Path) -> None:
    error = {"type": "system", "subtype": "api_error", "timestamp": _ttft_timestamp(1)}
    block = _assistant_block(3, "thinking", thinkingDurationMs=1_000)
    metadata = _response_metadata(tmp_path / "session.jsonl", [error, _api_request(), block, error])

    assert metadata["ttft_seconds"] == 2.0
    assert metadata["ttft_kind"] == "derived"


def _write_session(root: Path) -> Path:
    session_dir = root / "projects" / "-tmp-project"
    session_dir.mkdir(parents=True)
    path = session_dir / "session-1.jsonl"
    records = [
        {
            "type": "user",
            "sessionId": "session-1",
            "cwd": "/tmp/project",
            "timestamp": "2026-09-08T10:00:00Z",
            "message": {"role": "user", "content": "Track this Claude Code session"},
        },
        {
            "type": "assistant",
            "uuid": "wrapper-1",
            "timestamp": "2026-09-08T10:00:01Z",
            "message": {
                "id": "message-1",
                "role": "assistant",
                "model": "claude-sonnet-4-20250514",
                "usage": {
                    "input_tokens": 1_000,
                    "cache_read_input_tokens": 2_000,
                    "cache_creation_input_tokens": 500,
                    "output_tokens": 100,
                },
            },
        },
        # Claude Code can persist the same response in another wrapper record.
        {
            "type": "assistant",
            "uuid": "wrapper-2",
            "timestamp": "2026-09-08T10:00:02Z",
            "message": {
                "id": "message-1",
                "role": "assistant",
                "model": "claude-sonnet-4-20250514",
                "usage": {
                    "input_tokens": 1_000,
                    "cache_read_input_tokens": 2_000,
                    "cache_creation_input_tokens": 500,
                    "output_tokens": 100,
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "wrapper-3",
            "timestamp": "2026-09-08T10:01:00Z",
            "message": {
                "id": "message-2",
                "role": "assistant",
                "model": "claude-sonnet-4-20250514",
                "usage": {
                    "input_tokens": 400,
                    "cache_read_input_tokens": 2_600,
                    "output_tokens": 200,
                },
            },
        },
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return path


def test_claude_source_deduplicates_and_preserves_cache_metrics(tmp_path: Path) -> None:
    _write_session(tmp_path / ".claude")
    sessions = ClaudeCodeSource().extract_sessions(tmp_path / ".claude")

    assert len(sessions) == 1
    session = sessions[0]
    assert session.tool == "claude-code"
    assert session.provider == "claude"
    assert session.title == "Track this Claude Code session"
    assert session.call_count == 2
    assert session.usage.input_tokens == 6_000
    assert session.usage.total_input == 6_500
    assert session.usage.cached_input_tokens == 4_600
    assert session.usage.cache_write_tokens == 500
    assert session.usage.output_tokens == 300
    assert session.usage.total_tokens == 6_800
    assert session.cost is not None
    assert session.cost.source == "estimated"
    assert session.events[0].cost is not None


def test_claude_source_flows_through_registered_aggregator(tmp_path: Path) -> None:
    _write_session(tmp_path / ".claude")
    result = get_tool_usage(
        "cc",
        source_dirs={"claude-code": tmp_path / ".claude"},
        registry=legacy_file_source_registry(),
    )

    assert result["tool"] == "claude-code"
    assert result["summary"]["session_count"] == 1
    assert result["summary"]["call_count"] == 2
    assert result["summary"]["total_input"] == 6_500
    assert result["summary"]["cache_write"] == 500
    assert result["summary"]["total_tokens"] == 6_800
    assert result["sessions"][0]["pricing_status"] == "estimated"


def test_claude_5_5_session_extraction_and_reasoning_tokens(tmp_path: Path, monkeypatch) -> None:
    session_dir = tmp_path / "custom-claude" / "projects" / "-test-project"
    session_dir.mkdir(parents=True)
    session_file = session_dir / "session-5-5.jsonl"
    records = [
        {
            "type": "user",
            "sessionId": "session-5-5",
            "cwd": "/test/project",
            "timestamp": "2026-09-29T10:00:00Z",
            "message": {"role": "user", "content": "Help me build an app"},
        },
        {
            "type": "ai-title",
            "sessionId": "session-5-5",
            "aiTitle": "Full Stack Application Development",
        },
        {
            "type": "assistant",
            "uuid": "msg-1",
            "timestamp": "2026-09-29T10:00:05Z",
            "message": {
                "id": "msg-1",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 100_000,
                    "cache_creation_input_tokens": 1_000,
                    "output_tokens": 500,
                    "output_tokens_details": {"thinking_tokens": 120},
                    "cache_creation": {
                        "ephemeral_1h_input_tokens": 1_000,
                        "ephemeral_5m_input_tokens": 0,
                    },
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "msg-2",
            "timestamp": "2026-09-29T10:01:00Z",
            "message": {
                "id": "msg-2",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 50_000,
                    "cache_creation_input_tokens": 2_000,
                    "output_tokens": 800,
                    "output_tokens_details": {"thinking_tokens": 250},
                    "cache_creation": {
                        "ephemeral_1h_input_tokens": 2_000,
                        "ephemeral_5m_input_tokens": 0,
                    },
                },
            },
        },
    ]
    session_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    # Test discovery via CLAUDE_CONFIG_DIR
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-claude"))
    sessions = ClaudeCodeSource().extract_sessions()
    assert len(sessions) == 1
    s = sessions[0]
    assert s.title == "Full Stack Application Development"
    assert s.call_count == 2
    assert s.usage.reasoning_output_tokens == 370
    assert s.events[0].usage.reasoning_output_tokens == 120
    assert s.events[1].usage.reasoning_output_tokens == 250
    assert s.events[0].cost is not None
    assert s.events[1].cost is not None

    # Verify flow through aggregator and model breakdown
    result = get_tool_usage(
        "claude-code",
        claude_dir=tmp_path / "custom-claude",
        registry=legacy_file_source_registry(),
    )
    models = {m["canonical_model"]: m for m in result["models"]}
    assert "Claude Sonnet 5.5" in models
    assert "Claude Opus 5.5" in models
    assert models["Claude Sonnet 5.5"]["pricing_status"] == "known"
    assert models["Claude Opus 5.5"]["pricing_status"] == "known"
    assert models["Claude Sonnet 5.5"]["reasoning_output"] == 120
    assert models["Claude Opus 5.5"]["reasoning_output"] == 250


def test_claude_cache_hit_rate_counts_cache_writes(tmp_path: Path) -> None:
    session_dir = tmp_path / ".claude" / "projects" / "-tmp-project"
    session_dir.mkdir(parents=True)
    records = [
        {
            "type": "user",
            "sessionId": "session-cache",
            "cwd": "/tmp/project",
            "timestamp": "2026-09-08T10:00:00Z",
            "message": {"role": "user", "content": "Measure the cache hit rate"},
        },
        {
            "type": "assistant",
            "uuid": "msg-cache",
            "timestamp": "2026-09-08T10:00:01Z",
            "message": {
                "id": "msg-cache",
                "role": "assistant",
                "model": "claude-sonnet-4-20250514",
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 90,
                    "output_tokens": 5,
                },
            },
        },
    ]
    (session_dir / "session-cache.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )

    result = get_tool_usage(
        "claude-code",
        claude_dir=tmp_path / ".claude",
        registry=legacy_file_source_registry(),
    )

    # 900 cache read of 10 uncached + 900 read + 90 written (98.9 if writes were ignored).
    assert result["sessions"][0]["cache_hit_rate"] == 90.0
    assert result["models"][0]["cache_hit_rate"] == 90.0
    assert result["summary"]["cache_hit_rate"] == 90.0
    assert [day["cache_hit_rate"] for day in result["timeline"] if day["total_input"]] == [90.0]
