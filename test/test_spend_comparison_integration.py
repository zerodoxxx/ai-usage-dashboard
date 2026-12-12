"""Integration tests for spend attribution decomposition in usage comparison responses."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import src.app as app_module
from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient

# Keys consumed by src/static/js/analytics.js (DECOMPOSITION_COMPONENTS + cost_complete).
_ANALYTICS_JS_COMPONENT_KEYS = (
    "sessions",
    "calls_per_session",
    "tokens_per_call",
    "model_mix",
    "token_composition",
    "caching",
    "rate_tier",
    "other",
)
_PREVIOUS_MODEL_KEYS = {
    "key",
    "model",
    "tool",
    "cost_cached_usd",
    "total_tokens",
    "call_count",
    "tools",
}


def _session(
    tool: str,
    session_id: str,
    calls: list[tuple[datetime, str, int, int, int, float | None]],
    *,
    model: str = "gpt-5.6-sol",
) -> UsageSession:
    events = []
    total_input = 0
    total_cached = 0
    total_output = 0
    for index, (ts, call_model, uncached_in, cached_in, out, reported_cost) in enumerate(calls):
        total_input += uncached_in
        total_cached += cached_in
        total_output += out
        events.append(
            UsageEvent(
                timestamp=ts,
                model=call_model,
                usage=TokenUsage(
                    input_tokens=uncached_in + cached_in,
                    cached_input_tokens=cached_in,
                    output_tokens=out,
                    total_tokens=uncached_in + cached_in + out,
                ),
                event_id=f"{session_id}-{index}",
                cost=(
                    CostEstimate(reported_usd=reported_cost, source="reported")
                    if reported_cost is not None
                    else None
                ),
                metadata={"token_source": "reported", "estimated": False},
            )
        )
    return UsageSession(
        id=session_id,
        tool=tool,
        model=model,
        title=session_id,
        created_at=calls[0][0],
        activity_at=calls[-1][0],
        events=events,
        usage=TokenUsage(
            input_tokens=total_input + total_cached,
            cached_input_tokens=total_cached,
            output_tokens=total_output,
            total_tokens=total_input + total_cached + total_output,
        ),
        call_count=len(events),
        metadata={"token_source": "reported", "estimated": False},
    )


def _assert_no_private_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert not str(key).startswith("_"), f"Unexpected private key leaked: {key!r}"
            _assert_no_private_keys(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_private_keys(item)


def _assert_valid_decomposition(comparison: dict[str, object], *, expected_cost_complete: bool | None = None) -> None:
    assert "decomposition" in comparison
    decomposition = comparison["decomposition"]
    assert isinstance(decomposition, dict)
    assert set(decomposition.keys()) == {"components", "cost_complete"}
    assert isinstance(decomposition["cost_complete"], bool)
    if expected_cost_complete is not None:
        assert decomposition["cost_complete"] is expected_cost_complete

    components = decomposition["components"]
    assert isinstance(components, dict)
    assert tuple(components.keys()) == _ANALYTICS_JS_COMPONENT_KEYS
    for key in _ANALYTICS_JS_COMPONENT_KEYS:
        val = components[key]
        assert isinstance(val, (int, float))
        assert not isinstance(val, bool)

    delta_cost = round(float(comparison["delta"]["cost_cached_usd"]), 6)
    expected_delta = round(
        float(comparison["current"]["cost_cached_usd"]) - float(comparison["previous"]["cost_cached_usd"]),
        6,
    )
    assert delta_cost == expected_delta
    assert round(sum(float(v) for v in components.values()), 6) == delta_cost

    for model_row in comparison["previous"]["models"]:
        assert set(model_row.keys()) == _PREVIOUS_MODEL_KEYS


def test_real_filtered_usage_api_and_http_endpoint_include_reconciled_decomposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = ZoneInfo("UTC")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "prev-1",
            [
                (now - timedelta(days=10), "gpt-5.6-sol", 10_000, 0, 2_000, 1.25),
            ],
            model="gpt-5.6-sol",
        ),
    ])
    write_usage_sessions("claude", [
        _session(
            "claude",
            "curr-1",
            [
                (now - timedelta(days=2), "claude-opus-4-6", 12_000, 8_000, 4_000, 2.125),
                (now - timedelta(days=2) + timedelta(minutes=5), "claude-opus-4-6", 8_000, 12_000, 3_000, 1.875),
            ],
            model="claude-opus-4-6",
        ),
        _session(
            "claude",
            "curr-2",
            [
                (now - timedelta(days=1), "claude-sonnet-4-6", 15_000, 5_000, 2_500, 0.75),
            ],
            model="claude-sonnet-4-6",
        ),
    ])

    payload = aggregator.get_tool_usage("all", time_range="7d", now=now)
    _assert_no_private_keys(payload)
    comparison = payload["analytics"]["comparison"]
    assert comparison is not None
    assert comparison["previous"]["session_count"] == 1
    assert comparison["current"]["session_count"] == 2
    assert comparison["delta"]["cost_cached_usd"] == pytest.approx(3.5, abs=1e-6)
    _assert_valid_decomposition(comparison, expected_cost_complete=True)

    # Verify the HTTP /api/usage endpoint exposes the same structure and keys for analytics.js.
    monkeypatch.setattr(aggregator, "_resolve_now", lambda value=None: now if value is None else value)
    client = TestClient(app_module.app)
    resp = client.get("/api/usage?tool=all&time_range=7d")
    assert resp.status_code == 200
    http_payload = resp.json()
    _assert_no_private_keys(http_payload["analytics"])
    _assert_valid_decomposition(http_payload["analytics"]["comparison"], expected_cost_complete=True)


def test_deferred_comparison_omits_and_avoids_decomposition_until_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = ZoneInfo("UTC")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "nov-1",
            [(datetime(2026, 11, 5, 10, 0, 0, tzinfo=tz), "gpt-5.6-sol", 5_000, 0, 1_000, 0.8)],
            model="gpt-5.6-sol",
        ),
        _session(
            "codex",
            "dec-1",
            [(datetime(2026, 12, 5, 10, 0, 0, tzinfo=tz), "gpt-6-luna", 8_000, 4_000, 2_000, 1.95)],
            model="gpt-6-luna",
        ),
    ])

    calls: list[tuple[object, ...]] = []
    real_decompose = aggregator.decompose_spend

    def spy_decompose(*args, **kwargs):
        calls.append(args)
        return real_decompose(*args, **kwargs)

    monkeypatch.setattr(aggregator, "decompose_spend", spy_decompose)

    # Stage 1: comparison deferred -> no comparison, decompose_spend not called.
    deferred = aggregator.get_tool_usage(
        "all", time_range="month", defer=("heatmap", "comparison"), now=now,
    )
    assert deferred["analytics"]["comparison"] is None
    assert calls == []

    # Time range 'all' has no comparison -> decompose_spend not called.
    all_time = aggregator.get_tool_usage("all", time_range="all", now=now)
    assert all_time["analytics"]["comparison"] is None
    assert calls == []

    # Stage 2: deferred comparison resolved (via API without comparison in defer).
    monkeypatch.setattr(aggregator, "_resolve_now", lambda value=None: now if value is None else value)
    client = TestClient(app_module.app)
    resolved_resp = client.get("/api/usage?tool=all&time_range=month&defer=heatmap")
    assert resolved_resp.status_code == 200
    resolved = resolved_resp.json()
    _assert_no_private_keys(resolved["analytics"])
    assert len(calls) == 1
    _assert_valid_decomposition(resolved["analytics"]["comparison"], expected_cost_complete=True)


def test_partial_pricing_sets_cost_complete_false_and_reconciles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = ZoneInfo("UTC")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "prev-priced",
            [(now - timedelta(days=9), "gpt-5.6-sol", 5_000, 0, 1_000, 1.0)],
            model="gpt-5.6-sol",
        ),
        _session(
            "codex",
            "curr-priced",
            [(now - timedelta(days=2), "gpt-5.6-sol", 10_000, 0, 2_000, 2.0)],
            model="gpt-5.6-sol",
        ),
        _session(
            "codex",
            "curr-unpriced",
            [(now - timedelta(days=1), "totally-unknown-model-xyz", 4_000, 0, 1_000, None)],
            model="totally-unknown-model-xyz",
        ),
    ])

    payload = aggregator.get_tool_usage("codex", time_range="7d", now=now)
    comparison = payload["analytics"]["comparison"]
    assert comparison is not None
    _assert_valid_decomposition(comparison, expected_cost_complete=False)


def test_cached_comparison_and_fixed_range_do_not_mutate_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = ZoneInfo("UTC")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "prev-1",
            [(now - timedelta(days=10), "gpt-5.6-sol", 5_000, 0, 1_000, 0.5)],
            model="gpt-5.6-sol",
        ),
        _session(
            "codex",
            "curr-1",
            [(now - timedelta(days=2), "gpt-6-luna", 8_000, 2_000, 1_500, 1.25)],
            model="gpt-6-luna",
        ),
    ])

    first = aggregator.get_tool_usage("codex", time_range="7d", now=now)
    second = aggregator.get_tool_usage("codex", time_range="7d", now=now)
    assert first == second
    _assert_no_private_keys(first)
    _assert_valid_decomposition(first["analytics"]["comparison"], expected_cost_complete=True)

    # Mutating the returned payload must not corrupt cached comparison or decomposition.
    first["analytics"]["comparison"]["decomposition"]["components"]["sessions"] = 999.0
    third = aggregator.get_tool_usage("codex", time_range="7d", now=now)
    assert third == second

    # Fixed custom range also uses cache and includes decomposition.
    custom_first = aggregator.get_tool_usage(
        "codex", time_range="custom", start="2026-12-06", end="2026-12-12", now=now,
    )
    custom_second = aggregator.get_tool_usage(
        "codex", time_range="custom", start="2026-12-06", end="2026-12-12", now=now,
    )
    assert custom_first == custom_second
    _assert_valid_decomposition(custom_first["analytics"]["comparison"], expected_cost_complete=True)


def test_empty_periods_produce_zero_reconciled_decomposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = ZoneInfo("UTC")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=tz)

    empty_payload = aggregator.get_tool_usage("all", time_range="7d", now=now)
    empty_comparison = empty_payload["analytics"]["comparison"]
    assert empty_comparison is not None
    _assert_valid_decomposition(empty_comparison, expected_cost_complete=True)
    assert all(val == 0.0 for val in empty_comparison["decomposition"]["components"].values())

    # Empty previous + non-empty current also reconciles cleanly.
    write_usage_sessions("codex", [
        _session(
            "codex",
            "curr-only",
            [(now - timedelta(days=1), "gpt-5.6-sol", 4_000, 0, 1_000, 0.42)],
            model="gpt-5.6-sol",
        ),
    ])
    one_sided = aggregator.get_tool_usage("codex", time_range="7d", now=now)
    _assert_valid_decomposition(one_sided["analytics"]["comparison"], expected_cost_complete=True)
