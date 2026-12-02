"""Per-model time to first token from live aggregates and stored usage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.parsers.aggregator import _build_usage_data, _filter_usage_data, get_tool_usage
from src.parsers.contracts import UsageSession
from src.usage_store import write_usage_sessions

NOW = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)
TOOL = "antigravity"


def _event(seconds, *, kind="recorded", timestamp=NOW, output=100, **metadata) -> dict:
    return {
        "timestamp": timestamp.isoformat(),
        "input_tokens": 10,
        "output_tokens": output,
        "total_tokens": 10 + output,
        "metadata": {"ttft_seconds": seconds, "ttft_kind": kind, **metadata},
    }


def _session(events: list[dict], tool: str = TOOL) -> dict:
    return {
        "id": "ttft-session",
        "tool": tool,
        "model": "Gemini 3.8 Flash (High)",
        "created_at": (NOW - timedelta(days=3)).isoformat(),
        "call_count": len(events),
        "output": sum(event["output_tokens"] for event in events),
        "total_tokens": sum(event["total_tokens"] for event in events),
        "usage_events": events,
    }


def _model_row(*events: dict, tool: str = TOOL) -> dict:
    (row,) = _build_usage_data([_session(list(events), tool)], tool)["models"]
    return row


def test_ttft_reports_recorded_median_and_interpolated_percentiles() -> None:
    row = _model_row(_event(4.0), _event(0.5), _event(1.0))

    assert row["ttft_median_seconds"] == 1.0
    assert row["ttft_p10_seconds"] == 0.6
    assert row["ttft_p90_seconds"] == 3.4
    assert row["ttft_samples"] == 3
    assert row["ttft_status"] == "recorded"
    assert row["ttft_kinds"] == ["recorded"]


@pytest.mark.parametrize("trustworthy,duration,output", [
    (False, 2.0, 100),
    (True, 2.0, 8),
    (True, 0.5, 100),
])
def test_ttft_counts_when_tps_is_unavailable(trustworthy, duration, output) -> None:
    row = _model_row(_event(
        0.12345,
        output=output,
        tps_trustworthy=trustworthy,
        tps_duration_seconds=duration,
        tps_output_tokens=output,
    ))

    assert row["ttft_samples"] == 1
    assert row["ttft_median_seconds"] == row["ttft_p10_seconds"] == row["ttft_p90_seconds"] == 0.123
    assert {key: value for key, value in row.items() if key.startswith("tps")} == {
        "tps": None,
        "tps_median": None,
        "tps_p10": None,
        "tps_p90": None,
        "tps_calls": 0,
        "tps_output_tokens": 0,
        "tps_duration_seconds": 0.0,
        "tps_status": "unavailable",
    }


@pytest.mark.parametrize("tool,event", [
    (TOOL, _event(1, synthetic="session-residual")),
    (TOOL, _event(1, call_count=2)),
    (TOOL, _event(True)),
    (TOOL, _event(float("nan"))),
    (TOOL, _event(float("inf"))),
    (TOOL, _event(0)),
    (TOOL, _event(-1)),
    (TOOL, _event(301)),
    (TOOL, _event(10**400)),
    (TOOL, _event("1")),
    (TOOL, _event(1, kind="unknown")),
    (TOOL, _event(1, kind=["recorded"])),
    (TOOL, {**_event(1), "metadata": None}),
    ("other", _event(1)),
])
def test_ttft_excludes_ineligible_events(tool: str, event: dict) -> None:
    row = _model_row(event, tool=tool)

    assert row["ttft_samples"] == 0
    assert row["ttft_status"] == "unavailable"
    assert row["ttft_kinds"] == []
    assert row["ttft_median_seconds"] is None
    assert row["ttft_p10_seconds"] is None
    assert row["ttft_p90_seconds"] is None


def test_ttft_reports_approximate_status_and_distinct_kinds_for_mixed_samples() -> None:
    row = _model_row(_event(300, kind="derived"), _event(2.0))

    assert row["ttft_samples"] == 2
    assert row["ttft_median_seconds"] == 151.0
    assert row["ttft_status"] == "approximate"
    assert row["ttft_kinds"] == ["derived", "recorded"]


def test_ttft_measured_from_turn_start_is_approximate() -> None:
    row = _model_row(_event(2.5, kind="turn"), tool="codex")

    assert row["ttft_samples"] == 1
    assert row["ttft_median_seconds"] == 2.5
    assert row["ttft_status"] == "approximate"
    assert row["ttft_kinds"] == ["turn"]


def test_ttft_only_counts_events_inside_the_selected_range() -> None:
    session = _session([
        _event(12.0, kind="derived", timestamp=NOW - timedelta(days=2)),
        _event(2.0, timestamp=NOW - timedelta(hours=1)),
    ])

    (row,) = _filter_usage_data({"tool": TOOL, "sessions": [session]}, "24h", now=NOW)["models"]

    assert row["ttft_samples"] == 1
    assert row["ttft_median_seconds"] == 2.0
    assert row["ttft_status"] == "recorded"
    assert row["ttft_kinds"] == ["recorded"]


def test_ttft_is_aggregated_from_persisted_usage_events() -> None:
    session = UsageSession.from_legacy_dict(_session([_event(0.75), _event(1.25)]))
    assert write_usage_sessions(TOOL, [session]) == 1

    (row,) = get_tool_usage(TOOL)["models"]

    assert row["ttft_samples"] == 2
    assert row["ttft_median_seconds"] == 1.0
    assert row["ttft_p10_seconds"] == 0.8
    assert row["ttft_p90_seconds"] == 1.2
    assert row["ttft_status"] == "recorded"
    assert row["ttft_kinds"] == ["recorded"]
