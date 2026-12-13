"""Tests for estimated token share coverage across filtered sessions."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import src.parsers.aggregator as aggregator
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.parsers.estimate_coverage import build_estimate_coverage


@pytest.mark.parametrize("source", ["reported", "estimated", "unknown"])
@pytest.mark.parametrize("positions", [None, [3, 1, 3, 0], []])
def test_compact_coverage_matches_rows_without_expansion(monkeypatch, source, positions):
    rows = [
        {"input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 2, "token_source": "estimated"},
        {"uncached_input_tokens": 7, "cached_input_tokens": 2, "cache_write_tokens": 4, "token_source": "reported"},
        {"total_tokens": 19, "token_source": "unknown"},
        {"input_tokens": -2, "uncached_input_tokens": 6, "cached_input_tokens": 1, "output_tokens": 3},
    ]
    packed = CompactUsageEvents.pack(((row, 1, None, None) for row in rows), fallback_time=None)
    if positions is not None:
        packed = packed.select(positions)
    plain = list(packed)
    session = {"total_tokens": 100, "token_source": source}
    expected = build_estimate_coverage([session | {"usage_events": plain}])

    def refuse(*_args, **_kwargs):
        raise AssertionError("coverage expanded a packed event")

    monkeypatch.setattr(CompactUsageEvents, "_event", refuse)
    assert build_estimate_coverage([session | {"usage_events": packed}]) == expected


def test_empty_and_zero_token_sessions_return_none_pct():
    assert build_estimate_coverage([]) == {
        "estimated_tokens": 0,
        "total_tokens": 0,
        "estimated_pct": None,
        "unknown_tokens": 0,
    }
    assert build_estimate_coverage([
        {"id": "zero-est", "tool": "antigravity", "total_tokens": 0, "estimated": True, "token_source": "estimated"},
        {"id": "zero-rep", "tool": "codex", "total_tokens": 0, "estimated": False, "token_source": "reported"},
    ]) == {
        "estimated_tokens": 0,
        "total_tokens": 0,
        "estimated_pct": None,
        "unknown_tokens": 0,
    }


def test_mixed_sessions_and_event_provenance_without_double_counting():
    sessions = [
        # Reported Codex session
        {
            "id": "codex-1",
            "tool": "codex",
            "total_tokens": 1000,
            "estimated": False,
            "token_source": "reported",
        },
        # Recorded Antigravity session (reported tokens)
        {
            "id": "agy-rec-1",
            "tool": "antigravity",
            "total_tokens": 500,
            "estimated": False,
            "token_source": "reported",
        },
        # Estimated legacy Antigravity session
        {
            "id": "agy-est-1",
            "tool": "antigravity",
            "total_tokens": 500,
            "estimated": True,
            "token_source": "estimated",
        },
        # Mixed Antigravity session with event-level provenance;
        # cached_input_tokens and reasoning_output_tokens must not be double-counted.
        {
            "id": "agy-mixed-1",
            "tool": "antigravity",
            "total_tokens": 2000,
            "estimated": False,
            "token_source": "mixed",
            "usage_events": [
                {
                    "input_tokens": 800,
                    "cached_input_tokens": 300,
                    "output_tokens": 200,
                    "reasoning_output_tokens": 50,
                    "total_tokens": 1000,
                    "estimated": False,
                    "token_source": "reported",
                },
                {
                    "input_tokens": 700,
                    "cached_input_tokens": 100,
                    "output_tokens": 300,
                    "total_tokens": 1000,
                    "metadata": {"estimated": True, "token_source": "estimated"},
                },
            ],
        },
    ]

    coverage = build_estimate_coverage(sessions)
    # Total: 1000 + 500 + 500 + 2000 = 4000
    # Estimated: 500 (agy-est-1) + 1000 (second event of agy-mixed-1) = 1500
    assert coverage == {
        "estimated_tokens": 1500,
        "total_tokens": 4000,
        "estimated_pct": 37.5,
        "unknown_tokens": 0,
    }


def test_compact_events_and_residual_fallback_to_session_provenance():
    packed = CompactUsageEvents.pack(
        [
            (
                {
                    "input_tokens": 300,
                    "cached_input_tokens": 100,
                    "uncached_input_tokens": 200,
                    "output_tokens": 100,
                    "total_tokens": 400,
                    "timestamp": "2026-12-01T10:00:00+00:00",
                    "model": "claude-sonnet-4-6",
                },
                1,
                None,
                None,
            )
        ],
        fallback_time="2026-12-01T10:00:00+00:00",
    )
    sessions = [
        {
            "id": "compact-est",
            "tool": "antigravity",
            "total_tokens": 600,  # 400 in packed event + 200 residual
            "estimated": True,
            "token_source": "estimated",
            "usage_events": packed,
        },
    ]

    coverage = build_estimate_coverage(sessions)
    assert coverage == {
        "estimated_tokens": 600,
        "total_tokens": 600,
        "estimated_pct": 100.0,
        "unknown_tokens": 0,
    }


def test_distinguishes_cost_estimates_from_token_estimates():
    sessions = [
        # Tokens are reported, even though cost is estimated
        {
            "id": "reported-tokens-estimated-cost",
            "tool": "codex",
            "total_tokens": 800,
            "estimated": False,
            "token_source": "reported",
            "cost_source": "estimated",
            "pricing_status": "estimated",
            "reported_cost_usd": None,
        },
        # Tokens are reported, even though cost is unavailable
        {
            "id": "reported-tokens-unavailable-cost",
            "tool": "claude",
            "total_tokens": 200,
            "estimated": False,
            "token_source": "reported",
            "cost_source": "unavailable",
            "cost_available": False,
        },
        # Tokens are estimated, even though cost is reported
        {
            "id": "estimated-tokens-reported-cost",
            "tool": "antigravity",
            "total_tokens": 1000,
            "estimated": True,
            "token_source": "estimated",
            "cost_source": "reported",
            "reported_cost_usd": 0.42,
        },
    ]

    coverage = build_estimate_coverage(sessions)
    assert coverage == {
        "estimated_tokens": 1000,
        "total_tokens": 2000,
        "estimated_pct": 50.0,
        "unknown_tokens": 0,
    }


def test_unavailable_and_unknown_token_provenance():
    sessions = [
        # Explicit unavailable token_source
        {
            "id": "unavail-1",
            "tool": "antigravity",
            "total_tokens": 300,
            "token_source": "unavailable",
        },
        # Missing token provenance entirely (cost_source must not be used as fallback)
        {
            "id": "missing-prov-1",
            "tool": "antigravity",
            "total_tokens": 200,
            "cost_source": "estimated",
        },
        # Mixed session with events stripped -> unknown
        {
            "id": "mixed-stripped",
            "tool": "antigravity",
            "total_tokens": 500,
            "token_source": "mixed",
        },
    ]

    coverage = build_estimate_coverage(sessions)
    assert coverage == {
        "estimated_tokens": 0,
        "total_tokens": 1000,
        "estimated_pct": 0.0,
        "unknown_tokens": 1000,
    }


def test_mixed_compact_events_preserve_provenance_across_filtering_and_residuals():
    session = UsageSession(
        id="mixed-compact-1",
        tool="antigravity",
        provider="antigravity",
        model="claude-sonnet-4-6",
        created_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        usage=TokenUsage(input_tokens=1000, cached_input_tokens=200, output_tokens=500),
        metadata={"token_source": "mixed", "estimated": False},
        events=[
            UsageEvent(
                event_id="ev-rep",
                timestamp=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
                model="claude-sonnet-4-6",
                usage=TokenUsage(input_tokens=300, cached_input_tokens=100, output_tokens=100),
                metadata={"token_source": "reported", "estimated": False},
            ),
            UsageEvent(
                event_id="ev-est",
                timestamp=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
                model="claude-sonnet-4-6",
                usage=TokenUsage(input_tokens=400, cached_input_tokens=100, output_tokens=200),
                metadata={"token_source": "estimated", "estimated": True},
            ),
        ],
    )

    serialized = aggregator._serialize_extracted_session(session)
    assert isinstance(serialized["usage_events"], CompactUsageEvents)

    # Unfiltered: 400 reported + 600 estimated + 500 residual (unknown from 'mixed' session)
    assert build_estimate_coverage([serialized]) == {
        "estimated_tokens": 600,
        "total_tokens": 1500,
        "estimated_pct": 40.0,
        "unknown_tokens": 500,
    }

    # Filtered to only the estimated event
    filtered_est = aggregator._filter_sessions_between(
        [serialized],
        datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc),
        include_end=True,
    )
    assert len(filtered_est) == 1
    assert isinstance(filtered_est[0]["usage_events"], CompactUsageEvents)
    assert build_estimate_coverage(filtered_est) == {
        "estimated_tokens": 600,
        "total_tokens": 600,
        "estimated_pct": 100.0,
        "unknown_tokens": 0,
    }

    # Filtered to only the reported event
    filtered_rep = aggregator._filter_sessions_between(
        [serialized],
        datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
        include_end=True,
    )
    assert len(filtered_rep) == 1
    assert isinstance(filtered_rep[0]["usage_events"], CompactUsageEvents)
    assert build_estimate_coverage(filtered_rep) == {
        "estimated_tokens": 0,
        "total_tokens": 400,
        "estimated_pct": 0.0,
        "unknown_tokens": 0,
    }


def test_compact_events_preserve_unknown_provenance_and_state_roundtrip():
    packed = CompactUsageEvents.pack(
        [
            (
                {
                    "input_tokens": 200,
                    "output_tokens": 100,
                    "total_tokens": 300,
                    "metadata": {"token_source": "reported", "estimated": False},
                },
                1,
                None,
                None,
            ),
            (
                {
                    "input_tokens": 150,
                    "output_tokens": 50,
                    "total_tokens": 200,
                    "metadata": {"token_source": "unavailable"},
                },
                1,
                None,
                None,
            ),
            (
                {
                    "input_tokens": 75,
                    "output_tokens": 25,
                    "total_tokens": 100,
                },
                1,
                None,
                None,
            ),
        ],
        fallback_time="2026-12-01T10:00:00+00:00",
    )

    rebuilt = CompactUsageEvents.from_state(packed.to_state())
    session = {
        "id": "compact-prov-state",
        "tool": "antigravity",
        "total_tokens": 1000,  # 300 reported + 200 unknown + 100 fallback(est) + 400 residual(est)
        "estimated": True,
        "token_source": "estimated",
        "usage_events": rebuilt,
    }

    assert build_estimate_coverage([session]) == {
        "estimated_tokens": 500,
        "total_tokens": 1000,
        "estimated_pct": 50.0,
        "unknown_tokens": 200,
    }
