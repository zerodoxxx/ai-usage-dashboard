"""Tests for additive comparison details, projection_days, and summary estimate_coverage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions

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
    calls: list[tuple[datetime, float | None, str | None, int]],
    *,
    model: str = "gpt-6-luna",
    session_token_source: str | None = None,
    session_estimated: bool | None = None,
) -> UsageSession:
    events = []
    total_input = 0
    total_output = 0
    for index, (timestamp, cost, event_source, tokens) in enumerate(calls):
        inp = tokens
        out = 0
        total_input += inp
        total_output += out
        event_meta: dict[str, object] = {}
        if event_source is not None:
            event_meta["token_source"] = event_source
            event_meta["estimated"] = event_source == "estimated"
        events.append(
            UsageEvent(
                timestamp=timestamp,
                model=model,
                usage=TokenUsage(input_tokens=inp, output_tokens=out, total_tokens=tokens),
                event_id=f"{session_id}-{index}",
                cost=CostEstimate(reported_usd=cost, source="reported") if cost is not None else None,
                metadata=event_meta,
            )
        )
    metadata: dict[str, object] = {}
    if session_token_source is not None:
        metadata["token_source"] = session_token_source
    if session_estimated is not None:
        metadata["estimated"] = session_estimated
    return UsageSession(
        id=session_id,
        tool=tool,
        model=model,
        title=session_id,
        created_at=calls[0][0],
        activity_at=calls[-1][0],
        events=events,
        usage=TokenUsage(
            input_tokens=total_input,
            output_tokens=total_output,
            total_tokens=total_input + total_output,
        ),
        call_count=len(events),
        metadata=metadata,
    )


def _assert_no_private_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert not str(key).startswith("_"), f"Unexpected private key leaked: {key!r}"
            _assert_no_private_keys(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_private_keys(item)


def test_december_month_comparison_details_and_projections(monkeypatch: pytest.MonkeyPatch) -> None:
    tz = ZoneInfo("Asia/Kolkata")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 12, 12, 10, 23, 36, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "nov-1",
            [(datetime(2026, 11, 2, 12, 0, 0, tzinfo=tz), 1.5, "reported", 100)],
            model="gpt-5.6-sol",
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "nov-2",
            [(datetime(2026, 11, 10, 12, 0, 0, tzinfo=tz), 2.5, "reported", 120)],
            model="gpt-5.6-terra",
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "nov-late",
            [(datetime(2026, 11, 25, 12, 0, 0, tzinfo=tz), 10.0, "reported", 500)],
            model="gpt-6-luna",
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "dec-1",
            [
                (datetime(2026, 12, 1, 9, 0, 0, tzinfo=tz), 3.0, "reported", 150),
            ],
            model="gpt-5.6-sol",
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "dec-2",
            [
                (datetime(2026, 12, 12, 10, 0, 0, tzinfo=tz), 6.0, "estimated", 50),
            ],
            model="gpt-5.6-sol",
            session_token_source="estimated",
            session_estimated=True,
        ),
    ])

    result = aggregator.get_tool_usage("codex", time_range="month", now=now)
    _assert_no_private_keys(result)

    assert result["summary"]["estimate_coverage"] == {
        "estimated_tokens": 50,
        "total_tokens": 200,
        "estimated_pct": 25.0,
        "unknown_tokens": 0,
    }
    assert all("usage_events" not in s for s in result["sessions"])

    analytics = result["analytics"]
    elapsed = (
        now.astimezone(timezone.utc)
        - datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    ).total_seconds() / 86400.0
    assert analytics["projection_days"] == 31
    assert analytics["projected_30d_usd"] == round(9.0 / elapsed * 30.0, 6)
    assert analytics["monthly_projection_usd"] == round(9.0 / elapsed * 31.0, 6)
    assert analytics["projected_30d_usd"] != analytics["monthly_projection_usd"]

    comp = analytics["comparison"]
    assert comp["label"] == "previous calendar month to date"
    assert comp["current"] == {
        "start_date": "2026-12-01",
        "end_date": "2026-12-12",
        "total_tokens": 200,
        "cost_cached_usd": 9.0,
        "call_count": 2,
        "session_count": 2,
        "cost_per_session_usd": 4.5,
    }
    assert comp["previous"]["start_date"] == "2026-11-01"
    assert comp["previous"]["end_date"] == "2026-11-12"
    assert comp["previous"]["session_count"] == 2
    assert comp["previous"]["cost_per_session_usd"] == 2.0
    assert comp["previous"]["total_tokens"] == 220
    assert comp["previous"]["cost_cached_usd"] == 4.0
    assert comp["previous"]["call_count"] == 2
    for row in comp["previous"]["models"]:
        assert set(row.keys()) == _PREVIOUS_MODEL_KEYS
    assert comp["delta"] == {
        "total_tokens": -20,
        "cost_cached_usd": 5.0,
        "call_count": 0,
        "session_count": 0,
        "cost_per_session_usd": 2.5,
    }
    assert comp["change_pct"] == {
        "total_tokens": -9.09,
        "cost_cached_usd": 125.0,
        "call_count": 0.0,
        "session_count": 0.0,
        "cost_per_session_usd": 125.0,
    }


@pytest.mark.parametrize(
    ("now", "expected_feb_days", "expected_prev_end"),
    [
        (datetime(2026, 2, 15, 12, 0, 0, tzinfo=timezone.utc), 28, "2026-01-15"),
        (datetime(2024, 2, 15, 12, 0, 0, tzinfo=timezone.utc), 29, "2024-01-15"),
    ],
)
def test_short_february_month_projections_and_march_capping(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    expected_feb_days: int,
    expected_prev_end: str,
) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    write_usage_sessions("codex", [
        _session(
            "codex",
            "jan-early",
            [(datetime(now.year, 1, 10, 12, 0, 0, tzinfo=timezone.utc), 2.0, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "feb-early",
            [(datetime(now.year, 2, 5, 12, 0, 0, tzinfo=timezone.utc), 1.5, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "feb-end",
            [(datetime(now.year, 2, expected_feb_days, 20, 0, 0, tzinfo=timezone.utc), 3.5, "reported", 150)],
            session_token_source="reported",
            session_estimated=False,
        ),
    ])

    feb_res = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=now)
    feb_start = datetime(now.year, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
    elapsed = (now - feb_start).total_seconds() / 86400.0
    assert feb_res["analytics"]["projection_days"] == expected_feb_days
    assert feb_res["analytics"]["projected_30d_usd"] == round(1.5 / elapsed * 30.0, 6)
    assert feb_res["analytics"]["monthly_projection_usd"] == round(1.5 / elapsed * expected_feb_days, 6)
    assert feb_res["analytics"]["projected_30d_usd"] != feb_res["analytics"]["monthly_projection_usd"]
    assert feb_res["analytics"]["comparison"]["current"]["start_date"] == f"{now.year}-02-01"
    assert feb_res["analytics"]["comparison"]["current"]["end_date"] == f"{now.year}-02-15"
    assert feb_res["analytics"]["comparison"]["previous"]["start_date"] == f"{now.year}-01-01"
    assert feb_res["analytics"]["comparison"]["previous"]["end_date"] == expected_prev_end

    mar_now = datetime(now.year, 3, 30, 12, 0, 0, tzinfo=timezone.utc)
    mar_res = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=mar_now)
    mar_comp = mar_res["analytics"]["comparison"]
    assert mar_res["analytics"]["projection_days"] == 31
    assert mar_comp["current"]["start_date"] == f"{now.year}-03-01"
    assert mar_comp["current"]["end_date"] == f"{now.year}-03-30"
    assert mar_comp["previous"]["start_date"] == f"{now.year}-02-01"
    assert mar_comp["previous"]["end_date"] == f"{now.year}-02-{expected_feb_days:02d}"
    assert mar_comp["previous"]["session_count"] == 2
    assert mar_comp["previous"]["cost_per_session_usd"] == 2.5


def test_month_start_midnight_previous_end_date_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    result = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=now)
    prev = result["analytics"]["comparison"]["previous"]
    assert prev["start_date"] == "2026-11-01"
    assert prev["end_date"] == "2026-11-01"
    assert prev["start_date"] <= prev["end_date"]


def test_empty_and_zero_baseline_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    for time_range in ("month", "30d", "7d", "24h", "all"):
        empty = aggregator.get_tool_usage("codex", time_range=time_range, now=now)
        assert empty["summary"]["estimate_coverage"] == {
            "estimated_tokens": 0,
            "total_tokens": 0,
            "estimated_pct": None,
            "unknown_tokens": 0,
        }
        assert empty["analytics"]["projection_days"] == (31 if time_range == "month" else 30)
        if time_range == "all":
            assert empty["analytics"]["comparison"] is None
        else:
            comp = empty["analytics"]["comparison"]
            assert comp["current"]["session_count"] == 0
            assert comp["current"]["cost_per_session_usd"] is None
            assert comp["previous"]["session_count"] == 0
            assert comp["previous"]["cost_per_session_usd"] is None
            assert comp["delta"]["session_count"] == 0
            assert comp["delta"]["cost_per_session_usd"] is None
            assert all(v is None for v in comp["change_pct"].values())

    # Zero previous sessions, non-zero current sessions -> null cost_per_session_usd & null change_pct
    write_usage_sessions("codex", [
        _session(
            "codex",
            "curr-only-1",
            [(now - timedelta(days=1), 2.0, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "curr-only-2",
            [(now - timedelta(days=2), 1.0, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
    ])
    curr_only = aggregator.get_tool_usage("codex", time_range="7d", now=now)["analytics"]["comparison"]
    assert curr_only["current"]["session_count"] == 2
    assert curr_only["current"]["cost_per_session_usd"] == 1.5
    assert curr_only["previous"]["session_count"] == 0
    assert curr_only["previous"]["cost_per_session_usd"] is None
    assert curr_only["delta"]["session_count"] == 2
    assert curr_only["delta"]["cost_per_session_usd"] is None
    assert all(v is None for v in curr_only["change_pct"].values())

    # Zero-cost previous sessions vs priced current sessions -> 0.0 cost_per_session_usd and None change_pct
    write_usage_sessions("claude-code", [
        _session(
            "claude-code",
            "prev-zero-cost",
            [(now - timedelta(days=10), 0.0, "reported", 50)],
            model="claude-sonnet-5-5",
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "claude-code",
            "curr-paid",
            [(now - timedelta(days=1), 2.0, "reported", 100)],
            model="claude-sonnet-5-5",
            session_token_source="reported",
            session_estimated=False,
        ),
    ])
    zero_cost = aggregator.get_tool_usage("claude-code", time_range="7d", now=now)["analytics"]["comparison"]
    assert zero_cost["previous"]["session_count"] == 1
    assert zero_cost["previous"]["cost_per_session_usd"] == 0.0
    assert zero_cost["current"]["session_count"] == 1
    assert zero_cost["current"]["cost_per_session_usd"] == 2.0
    assert zero_cost["delta"]["cost_per_session_usd"] == 2.0
    assert zero_cost["change_pct"]["cost_per_session_usd"] is None
    assert zero_cost["change_pct"]["cost_cached_usd"] is None
    assert zero_cost["change_pct"]["session_count"] == 0.0
    assert zero_cost["change_pct"]["total_tokens"] == 100.0

    # Zero current sessions vs priced previous sessions
    zero_curr = aggregator.get_tool_usage(
        "claude-code",
        time_range="custom",
        start="2026-12-20",
        end="2026-12-22",
        now=now,
    )
    assert zero_curr["analytics"]["comparison"]["current"]["session_count"] == 0
    assert zero_curr["analytics"]["comparison"]["current"]["cost_per_session_usd"] is None
    assert zero_curr["analytics"]["comparison"]["previous"]["session_count"] == 0


def test_filter_defer_and_projection_consistency(monkeypatch: pytest.MonkeyPatch) -> None:
    tz = ZoneInfo("Asia/Kolkata")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 12, 12, 10, 23, 36, tzinfo=tz)

    write_usage_sessions("codex", [
        _session(
            "codex",
            "codex-prev",
            [(datetime(2026, 11, 25, 10, 0, 0, tzinfo=tz), 1.0, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
        _session(
            "codex",
            "codex-curr",
            [(datetime(2026, 12, 5, 10, 0, 0, tzinfo=tz), 3.0, "reported", 300)],
            session_token_source="reported",
            session_estimated=False,
        ),
    ])
    write_usage_sessions("antigravity", [
        _session(
            "antigravity",
            "agy-curr",
            [(datetime(2026, 12, 6, 10, 0, 0, tzinfo=tz), 2.0, "estimated", 200)],
            model="gemini-3-pro",
            session_token_source="estimated",
            session_estimated=True,
        ),
    ])

    full_all = aggregator.get_tool_usage("all", time_range="month", now=now)
    deferred_all = aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"), now=now)
    no_sessions = aggregator.get_tool_usage(
        "all", time_range="month", include_sessions=False, include_cost_breakdown=True, now=now,
    )
    codex_only = aggregator.get_tool_usage("codex", time_range="month", now=now)

    assert full_all["summary"]["estimate_coverage"] == {
        "estimated_tokens": 200,
        "total_tokens": 500,
        "estimated_pct": 40.0,
        "unknown_tokens": 0,
    }
    assert deferred_all["summary"] == full_all["summary"]
    assert deferred_all["analytics"]["projection_days"] == 31
    assert deferred_all["analytics"]["projected_30d_usd"] == full_all["analytics"]["projected_30d_usd"]
    assert deferred_all["analytics"]["monthly_projection_usd"] == full_all["analytics"]["monthly_projection_usd"]
    assert deferred_all["analytics"]["comparison"] is None

    assert no_sessions["summary"]["estimate_coverage"] == full_all["summary"]["estimate_coverage"]
    assert "cost_split_usd" in no_sessions["summary"]
    assert no_sessions["analytics"]["comparison"] == full_all["analytics"]["comparison"]

    assert codex_only["summary"]["estimate_coverage"] == {
        "estimated_tokens": 0,
        "total_tokens": 300,
        "estimated_pct": 0.0,
        "unknown_tokens": 0,
    }
    assert codex_only["analytics"]["comparison"]["current"]["session_count"] == 1
    assert codex_only["analytics"]["comparison"]["current"]["cost_per_session_usd"] == 3.0

    # Closed custom range: 2026-12-01..2026-12-10 -> previous 2026-11-21..2026-11-30
    custom = aggregator.get_tool_usage(
        "codex", time_range="custom", start="2026-12-01", end="2026-12-10", now=now,
    )
    assert custom["analytics"]["projection_days"] == 30
    assert custom["analytics"]["projected_30d_usd"] == custom["analytics"]["monthly_projection_usd"]
    comp = custom["analytics"]["comparison"]
    assert comp["label"] == "previous 10 days"
    assert comp["current"]["start_date"] == "2026-12-01"
    assert comp["current"]["end_date"] == "2026-12-10"
    assert comp["previous"]["start_date"] == "2026-11-21"
    assert comp["previous"]["end_date"] == "2026-11-30"
    assert comp["previous"]["session_count"] == 1
    assert comp["previous"]["cost_per_session_usd"] == 1.0


def test_event_slicing_computes_estimate_coverage_before_stripping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    # 1. Mixed per-event provenance packed into CompactUsageEvents (and plain dict list)
    #    spanning previous and current 7d windows.
    spanning_mixed = _session(
        "antigravity",
        "spanning-mixed",
        [
            (datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc), 1.0, "estimated", 800),
            (datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc), 3.0, "reported", 200),
        ],
        model="gemini-3-pro",
        session_token_source="mixed",
        session_estimated=False,
    )
    serialized = aggregator._serialize_extracted_session(spanning_mixed)
    snapshot = aggregator._PricedSessions([serialized])
    raw = {"tool": "antigravity", "sessions": [serialized]}

    cached_7d = aggregator._filter_usage_data(raw, "7d", now=now, snapshot=snapshot)
    direct_7d = aggregator._filter_usage_data(raw, "7d", now=now)
    assert cached_7d == direct_7d
    assert len(cached_7d["sessions"]) == 1
    assert "usage_events" not in cached_7d["sessions"][0]
    # Only the Dec 9 reported event (200 tokens) is inside 7d; Dec 2 estimated event (800 tokens) is excluded.
    assert cached_7d["summary"]["estimate_coverage"] == {
        "estimated_tokens": 0,
        "total_tokens": 200,
        "estimated_pct": 0.0,
        "unknown_tokens": 0,
    }
    comp = cached_7d["analytics"]["comparison"]
    assert comp["current"]["session_count"] == 1
    assert comp["current"]["cost_per_session_usd"] == 3.0
    assert comp["previous"]["session_count"] == 1
    assert comp["previous"]["cost_per_session_usd"] == 1.0

    # All-time includes both events (800 estimated + 200 reported = 80%).
    cached_all = aggregator._filter_usage_data(raw, "all", now=now, snapshot=snapshot)
    assert cached_all["summary"]["estimate_coverage"] == {
        "estimated_tokens": 800,
        "total_tokens": 1000,
        "estimated_pct": 80.0,
        "unknown_tokens": 0,
    }

    # 2. Store-backed event slicing with session-level provenance.
    spanning_est = _session(
        "antigravity",
        "spanning-est",
        [
            (datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc), 1.0, "estimated", 800),
            (datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc), 3.0, "estimated", 200),
        ],
        model="gemini-3-pro",
        session_token_source="estimated",
        session_estimated=True,
    )
    write_usage_sessions("antigravity", [spanning_est])
    store_7d = aggregator.get_tool_usage("antigravity", time_range="7d", now=now)
    assert store_7d["summary"]["estimate_coverage"] == {
        "estimated_tokens": 200,
        "total_tokens": 200,
        "estimated_pct": 100.0,
        "unknown_tokens": 0,
    }
    assert store_7d["analytics"]["comparison"]["current"]["session_count"] == 1
    assert store_7d["analytics"]["comparison"]["previous"]["session_count"] == 1


def test_stale_cache_and_private_models_on_cached_previous_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    current = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    sessions = [
        aggregator._serialize_extracted_session(
            _session(
                "codex",
                "prev-edge",
                [(current - timedelta(days=14) + timedelta(seconds=10), 2.0, "reported", 100)],
                model="gpt-5.6-sol",
                session_token_source="reported",
                session_estimated=False,
            )
        ),
        aggregator._serialize_extracted_session(
            _session(
                "codex",
                "curr-mid",
                [(current - timedelta(days=3), 4.0, "reported", 200)],
                model="gpt-6-luna",
                session_token_source="reported",
                session_estimated=False,
            )
        ),
    ]
    snapshot = aggregator._PricedSessions(sessions)
    raw = {"tool": "codex", "sessions": sessions}

    first = aggregator._filter_usage_data(raw, "7d", current, snapshot=snapshot)
    _assert_no_private_keys(first)
    assert first["analytics"]["comparison"]["current"]["start_date"] == "2026-12-05"
    assert first["analytics"]["comparison"]["current"]["end_date"] == "2026-12-12"
    assert first["analytics"]["comparison"]["previous"]["start_date"] == "2026-11-28"
    assert first["analytics"]["comparison"]["previous"]["end_date"] == "2026-12-05"

    # Private _models is kept on cached previous summary for later spend decomposition,
    # while public previous.models keeps exact keys.
    cached_entry = snapshot.comparison_ranges[("codex", "7d", None)][1]
    assert "_models" in cached_entry
    assert len(cached_entry["_models"]) == 1
    assert "est_cost_cached_usd" in cached_entry["_models"][0]
    assert "uncached_input" in cached_entry["_models"][0]
    assert set(first["analytics"]["comparison"]["previous"]["models"][0].keys()) == _PREVIOUS_MODEL_KEYS

    # Advance 1 day later without crossing any session boundary -> membership cache hits,
    # yet dates must update cleanly and match uncached evaluation.
    shifted = current + timedelta(days=1)
    cached_shifted = aggregator._filter_usage_data(raw, "7d", shifted, snapshot=snapshot)
    uncached_shifted = aggregator._filter_usage_data(raw, "7d", shifted)
    assert cached_shifted == uncached_shifted
    assert cached_shifted["analytics"]["comparison"]["current"]["start_date"] == "2026-12-06"
    assert cached_shifted["analytics"]["comparison"]["current"]["end_date"] == "2026-12-13"
    assert cached_shifted["analytics"]["comparison"]["previous"]["start_date"] == "2026-11-29"
    assert cached_shifted["analytics"]["comparison"]["previous"]["end_date"] == "2026-12-06"

    # Store mutation invalidates cached snapshot and recomputes estimate_coverage & comparison.
    write_usage_sessions("codex", [
        _session(
            "codex",
            "store-1",
            [(current - timedelta(days=1), 1.0, "reported", 100)],
            session_token_source="reported",
            session_estimated=False,
        ),
    ])
    before_write = aggregator.get_tool_usage("codex", time_range="7d", now=current)
    assert before_write["summary"]["estimate_coverage"]["estimated_pct"] == 0.0
    assert before_write["analytics"]["comparison"]["current"]["session_count"] == 1

    write_usage_sessions("codex", [
        _session(
            "codex",
            "store-2",
            [(current - timedelta(hours=2), 3.0, "estimated", 300)],
            session_token_source="estimated",
            session_estimated=True,
        ),
    ])
    after_write = aggregator.get_tool_usage("codex", time_range="7d", now=current)
    assert after_write["summary"]["estimate_coverage"] == {
        "estimated_tokens": 300,
        "total_tokens": 400,
        "estimated_pct": 75.0,
        "unknown_tokens": 0,
    }
    assert after_write["analytics"]["comparison"]["current"]["session_count"] == 2
    assert after_write["analytics"]["comparison"]["current"]["cost_per_session_usd"] == 2.0


def test_legacy_eventless_dict_without_provenance_or_end_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    legacy_payload = {
        "tool": "codex",
        "sessions": [
            {
                "id": "legacy-prev",
                "tool": "codex",
                "model": "gpt-5.6-sol",
                "created_at": "2026-11-05T10:00:00+00:00",
                "call_count": 2,
                "uncached_input": 100,
                "cached_input": 0,
                "total_input": 100,
                "output": 50,
                "reasoning_output": 0,
                "total_tokens": 150,
                "cost_cached_usd": 1.0,
            },
            {
                "id": "legacy-curr",
                "tool": "codex",
                "model": "gpt-6-luna",
                "created_at": "2026-12-05T10:00:00+00:00",
                "call_count": 4,
                "uncached_input": 200,
                "cached_input": 0,
                "total_input": 200,
                "output": 100,
                "reasoning_output": 0,
                "total_tokens": 300,
                "cost_cached_usd": 3.0,
            },
        ],
    }

    res = aggregator._filter_usage_data(legacy_payload, "month", now=now)
    _assert_no_private_keys(res)
    assert res["summary"]["estimate_coverage"] == {
        "estimated_tokens": 0,
        "total_tokens": 300,
        "estimated_pct": 0.0,
        "unknown_tokens": 300,
    }
    assert res["analytics"]["projection_days"] == 31
    assert res["analytics"]["projected_30d_usd"] != res["analytics"]["monthly_projection_usd"]
    comp = res["analytics"]["comparison"]
    assert comp["label"] == "previous calendar month to date"
    assert comp["current"]["session_count"] == 1
    assert comp["current"]["cost_per_session_usd"] == 3.0
    assert comp["previous"]["session_count"] == 1
    assert comp["previous"]["cost_per_session_usd"] == 1.0
    assert comp["delta"]["session_count"] == 0
    assert comp["delta"]["cost_per_session_usd"] == 2.0
    assert comp["change_pct"]["cost_per_session_usd"] == 200.0


@pytest.mark.parametrize("tool", ["all", "codex"])
def test_current_comparison_models_reused_until_window_membership_changes(
    monkeypatch: pytest.MonkeyPatch, tool: str,
) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    write_usage_sessions("codex", [
        _session("codex", "previous", [(now - timedelta(days=10), 1.0, "reported", 50)]),
        _session("codex", "current", [(now - timedelta(days=2), 2.0, "reported", 100)]),
        _session("codex", "future", [(now + timedelta(minutes=2), 3.0, "reported", 150)]),
    ])
    original = aggregator._aggregate_models
    comparisons = []

    def count_comparison_models(sessions, selected_tool, *, include_tier_details=False, **kwargs):
        if include_tier_details:
            comparisons.append(tuple(session["id"] for session in sessions))
        return original(sessions, selected_tool, include_tier_details=include_tier_details, **kwargs)

    monkeypatch.setattr(aggregator, "_aggregate_models", count_comparison_models)
    aggregator.get_tool_usage(tool, time_range="7d", now=now, defer=("comparison",))
    assert comparisons == []
    first = aggregator.get_tool_usage(tool, time_range="7d", now=now)
    assert len(comparisons) == 2
    later = aggregator.get_tool_usage(tool, time_range="7d", now=now + timedelta(minutes=1))
    assert len(comparisons) == 2
    assert later["analytics"]["comparison"] == first["analytics"]["comparison"]

    changed = aggregator.get_tool_usage(tool, time_range="7d", now=now + timedelta(minutes=3))
    assert len(comparisons) == 3
    assert changed["analytics"]["comparison"]["current"]["total_tokens"] == 250
    _assert_no_private_keys(changed)
    aggregator._SESSION_CACHE.clear()
    fresh = aggregator.get_tool_usage(tool, time_range="7d", now=now + timedelta(minutes=3))
    assert changed == fresh

    before = len(comparisons)
    expired = aggregator.get_tool_usage(tool, time_range="7d", now=now + timedelta(days=6))
    assert len(comparisons) > before
    aggregator._SESSION_CACHE.clear()
    fresh_expired = aggregator.get_tool_usage(tool, time_range="7d", now=now + timedelta(days=6))
    assert expired == fresh_expired
