"""Parity and cache-safety tests for bill-first bounded loading and defer."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.parsers.store_source import StoreUsageSource
from src.pricing import PRICING_CATALOG
from src.usage_store import write_usage_sessions


@pytest.fixture(autouse=True)
def _reset_caches():
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    yield
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, current: datetime, tz_name: str) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setenv("AI_USAGE_TIMEZONE", tz_name)
    monkeypatch.setattr(aggregator, "datetime", Clock)


def _seed_parity_fixture(db_path: Path, anchor: datetime) -> None:
    local_tz = anchor.tzinfo or timezone.utc
    month_start = anchor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_mid = (month_start - timedelta(days=12)).replace(hour=14, minute=0, second=0, microsecond=0)
    heatmap_edge = (anchor - timedelta(days=29)).replace(hour=10, minute=0, second=0, microsecond=0)
    old_horizon = anchor - timedelta(days=120)

    def u(inp: int, out: int = 20, cached: int = 5) -> TokenUsage:
        return TokenUsage(
            input_tokens=inp,
            cached_input_tokens=cached,
            output_tokens=out,
            total_tokens=inp + out,
        )

    def est(inp: int, out: int = 20) -> CostEstimate:
        return CostEstimate(
            cached_usd=round(inp * 1e-6, 6),
            uncached_usd=round((inp + out) * 1.5e-6, 6),
            savings_usd=round(inp * 5e-7, 6),
            source="estimated",
        )

    sessions_codex = [
        # 1. Spanning month start and heatmap edge
        UsageSession(
            id="spanning-month",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Spanning",
            created_at=heatmap_edge,
            start_time=heatmap_edge,
            end_time=anchor - timedelta(hours=1),
            activity_at=anchor - timedelta(hours=1),
            usage=u(4_000, 80),
            events=[
                UsageEvent(timestamp=heatmap_edge, model="gpt-6-luna", usage=u(1_000), cost=est(1_000), event_id="span-1"),
                UsageEvent(timestamp=month_start - timedelta(hours=2), model="gpt-6-luna", usage=u(1_000), cost=est(1_000), event_id="span-2"),
                UsageEvent(timestamp=month_start + timedelta(seconds=15), model="gpt-6-luna", usage=u(1_000), cost=est(1_000), event_id="span-3"),
                UsageEvent(timestamp=anchor - timedelta(hours=1), model="gpt-6-luna", usage=u(1_000), cost=est(1_000), event_id="span-4"),
            ],
            call_count=4,
        ),
        # 2. Eventless session with only activity_at (recent)
        UsageSession(
            id="eventless-recent",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Eventless Recent",
            activity_at=anchor - timedelta(hours=3),
            usage=u(500, 10),
            cost=est(500, 10),
            events=[],
            call_count=1,
        ),
        # 2b. Eventless session in previous month (for comparison)
        UsageSession(
            id="eventless-prev",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Eventless Prev",
            activity_at=prev_month_mid,
            usage=u(700, 10),
            cost=est(700, 10),
            events=[],
            call_count=1,
        ),
        # 3. Untimed event mixed with timed event
        UsageSession(
            id="untimed-mixed",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Untimed Mixed",
            created_at=anchor - timedelta(hours=2),
            activity_at=anchor - timedelta(hours=2),
            usage=u(600, 20),
            events=[
                UsageEvent(timestamp=anchor - timedelta(hours=2), model="gpt-6-luna", usage=u(300, 10), cost=est(300, 10), event_id="um-1"),
                UsageEvent(timestamp=None, model="gpt-6-luna", usage=u(300, 10), cost=est(300, 10), event_id="um-2"),
            ],
            call_count=2,
        ),
        # 4. Non-canonical / legacy offset session (updated to raw offset below)
        UsageSession(
            id="legacy-offset",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Legacy Offset",
            created_at=prev_month_mid,
            start_time=prev_month_mid,
            end_time=prev_month_mid,
            activity_at=prev_month_mid,
            usage=u(800, 15),
            events=[
                UsageEvent(timestamp=prev_month_mid, model="gpt-6-luna", usage=u(800, 15), cost=est(800, 15), event_id="leg-1"),
            ],
            call_count=1,
        ),
        # 5. Reported-cost residual session
        UsageSession(
            id="reported-residual",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Reported Residual",
            created_at=anchor - timedelta(days=2),
            activity_at=anchor - timedelta(days=2),
            usage=u(1_500, 50),
            cost=CostEstimate(cached_usd=1.25, uncached_usd=1.50, savings_usd=0.25, reported_usd=1.25, source="reported"),
            events=[
                UsageEvent(timestamp=anchor - timedelta(days=2), model="gpt-6-luna", usage=u(500, 10), event_id="rr-1"),
            ],
            call_count=3,
        ),
        # 6. Future-dated event
        UsageSession(
            id="future-events",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Future Events",
            created_at=anchor - timedelta(hours=4),
            activity_at=anchor + timedelta(days=5),
            usage=u(900, 30),
            events=[
                UsageEvent(timestamp=anchor - timedelta(hours=4), model="gpt-6-luna", usage=u(400, 10), cost=est(400, 10), event_id="fut-1"),
                UsageEvent(timestamp=anchor + timedelta(days=5), model="gpt-6-luna", usage=u(500, 20), cost=est(500, 20), event_id="fut-2"),
            ],
            call_count=2,
        ),
        # 7. Old sessions beyond horizon (priced and unpriced)
        UsageSession(
            id="old-beyond-horizon",
            tool="codex",
            provider="codex",
            model="gpt-6-luna",
            title="Old Priced",
            created_at=old_horizon,
            start_time=old_horizon,
            end_time=old_horizon,
            activity_at=old_horizon,
            usage=u(2_000, 40),
            events=[
                UsageEvent(timestamp=old_horizon, model="gpt-6-luna", usage=u(2_000, 40), cost=est(2_000, 40), event_id="old-1"),
            ],
            call_count=1,
        ),
        UsageSession(
            id="old-unpriced",
            tool="codex",
            provider="codex",
            model="ancient-unpriced-model",
            title="Old Unpriced",
            created_at=old_horizon - timedelta(days=10),
            start_time=old_horizon - timedelta(days=10),
            end_time=old_horizon - timedelta(days=10),
            activity_at=old_horizon - timedelta(days=10),
            usage=u(300, 10),
            events=[
                UsageEvent(timestamp=old_horizon - timedelta(days=10), model="ancient-unpriced-model", usage=u(300, 10), event_id="old-u-1"),
            ],
            call_count=1,
        ),
    ]
    write_usage_sessions("codex", sessions_codex, db_path)

    # Also seed a second provider active in the heatmap window only (outside 24h/7d)
    write_usage_sessions("claude-code", [
        UsageSession(
            id="claude-heatmap",
            tool="claude-code",
            provider="claude",
            model="claude-sonnet-4-5",
            title="Claude Heatmap",
            created_at=anchor - timedelta(days=20),
            activity_at=anchor - timedelta(days=20),
            usage=u(1_200, 40),
            events=[
                UsageEvent(timestamp=anchor - timedelta(days=20), model="claude-sonnet-4-5", usage=u(1_200, 40), event_id="cl-hm-1"),
            ],
            call_count=1,
        ),
    ], db_path)

    # Force non-canonical +05:30 / Z timestamps directly in SQLite on legacy-offset
    offset_ts = prev_month_mid.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    z_ts = prev_month_mid.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "UPDATE sessions SET timestamp = ?, created_at = ?, activity_at = ? WHERE session_id = ?",
            (offset_ts, offset_ts, offset_ts, "codex:legacy-offset"),
        )
        connection.execute(
            "UPDATE token_events SET timestamp = ? WHERE session_id = ?",
            (z_ts, "codex:legacy-offset"),
        )
        # Ensure eventless-recent has NULL created_at/start_time/end_time in SQLite
        connection.execute(
            "UPDATE sessions SET created_at = NULL, start_time = NULL, end_time = NULL WHERE session_id IN (?, ?)",
            ("codex:eventless-recent", "codex:eventless-prev"),
        )
    del local_tz


_CLOCK_CASES = [
    ("day1-midnight", datetime(2026, 4, 1, 0, 0, 30, tzinfo=timezone.utc), "UTC"),
    ("mar1-after-feb", datetime(2026, 3, 1, 0, 0, 30, tzinfo=timezone.utc), "UTC"),
    ("last-day-31", datetime(2026, 3, 31, 23, 59, 30, tzinfo=timezone.utc), "UTC"),
    ("ny-march-dst", datetime(2026, 3, 8, 12, 0, 0, tzinfo=ZoneInfo("America/New_York")), "America/New_York"),
    ("ny-nov-dst", datetime(2026, 11, 1, 12, 0, 0, tzinfo=ZoneInfo("America/New_York")), "America/New_York"),
    ("kolkata", datetime(2026, 3, 1, 0, 0, 30, tzinfo=ZoneInfo("Asia/Kolkata")), "Asia/Kolkata"),
]


@pytest.mark.parametrize("with_usage", [False, True])
@pytest.mark.parametrize(("_label", "now", "tz_name"), _CLOCK_CASES)
def test_bill_only_matches_month_summary_without_building_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, with_usage: bool,
    _label: str, now: datetime, tz_name: str,
) -> None:
    db_path = tmp_path / "bill-only.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _freeze_clock(monkeypatch, now, tz_name)
    if with_usage:
        _seed_parity_fixture(db_path, now)
        usage = TokenUsage(input_tokens=100, output_tokens=10)
        write_usage_sessions("codex", [
            UsageSession(
                id="unknown-model", tool="codex", model="unknown-bill-model",
                created_at=now, activity_at=now, usage=usage,
                events=[UsageEvent(timestamp=now, model="unknown-bill-model", usage=usage)],
                call_count=1,
            ),
            UsageSession(
                id="reported-unknown", tool="codex", model="reported-unknown-model",
                created_at=now, activity_at=now, usage=usage,
                cost=CostEstimate(cached_usd=1, uncached_usd=1, savings_usd=0, reported_usd=1, source="reported"),
                events=[UsageEvent(timestamp=now, model="reported-unknown-model", usage=usage,
                                   cost=CostEstimate(cached_usd=1, uncached_usd=1, savings_usd=0,
                                                     reported_usd=1, source="reported"))],
                call_count=1,
            ),
            UsageSession(
                id="mixed-unpriced", tool="codex", model="unknown-bill-model",
                created_at=now, activity_at=now,
                usage=TokenUsage(input_tokens=200, output_tokens=20),
                events=[
                    UsageEvent(timestamp=now, model="reported-unknown-model", usage=usage,
                               cost=CostEstimate(cached_usd=1, uncached_usd=1, savings_usd=0,
                                                 reported_usd=1, source="reported")),
                    UsageEvent(timestamp=None, model="unknown-bill-model", usage=usage),
                ],
                call_count=2,
            ),
            UsageSession(
                id="untimed-unpriced", tool="codex", model="untimed-unknown-model",
                created_at=now, activity_at=now, usage=usage,
                events=[UsageEvent(timestamp=None, model="other-unknown-model", usage=usage)],
                call_count=1,
            ),
        ], db_path)
    else:
        write_usage_sessions("codex", [], db_path)

    options = dict(time_range="month", include_sessions=False, include_cost_breakdown=True,
                   defer=("comparison", "heatmap", "session_groups"), now=now)
    expected = aggregator.get_tool_usage("all", **options)
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    for name in ("_aggregate_usage_history", "_aggregate_models", "_build_heatmap_daily", "_session_model_contributions"):
        monkeypatch.setattr(aggregator, name, Mock(side_effect=AssertionError(name)))
    bill = aggregator.get_tool_usage("all", _bill_only=True, **options)
    assert set(bill) == {"view", "tool", "time_range", "timezone", "summary", "analytics", "store"}
    assert bill["view"] == "bill"
    assert bill["summary"] == expected["summary"]
    assert bill["store"] == expected["store"]
    for key in ("monthly_projection_usd", "projected_30d_usd", "projection_basis"):
        assert bill["analytics"][key] == expected["analytics"][key]


def test_month_bill_reuses_window_until_membership_changes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    now = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
    db_path = tmp_path / "bill-window.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _freeze_clock(monkeypatch, now, "UTC")
    _seed_parity_fixture(db_path, now)
    options = dict(time_range="month", include_sessions=False, include_cost_breakdown=True,
                   defer=("comparison", "heatmap", "session_groups"))
    future = now + timedelta(days=6)
    expected = aggregator.get_tool_usage("all", now=now, **options)
    expected_future = aggregator.get_tool_usage("all", now=future, **options)
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    sliced = Mock(wraps=aggregator._slice_session)
    monkeypatch.setattr(aggregator, "_slice_session", sliced)

    first = aggregator.get_tool_usage("all", now=now, _bill_only=True, **options)
    assert first["summary"] == expected["summary"]
    count = sliced.call_count
    assert count > 0
    first["summary"]["total_tokens"] = -1
    second = aggregator.get_tool_usage("all", now=now + timedelta(hours=1), _bill_only=True, **options)
    assert sliced.call_count == count
    assert second["summary"] == expected["summary"]
    assert second["analytics"]["monthly_projection_usd"] != first["analytics"]["monthly_projection_usd"]

    updated = aggregator.get_tool_usage("all", now=future, _bill_only=True, **options)
    assert sliced.call_count > count
    assert updated["summary"] == expected_future["summary"]


@pytest.mark.parametrize(("label", "clock_dt", "tz_name"), _CLOCK_CASES, ids=[c[0] for c in _CLOCK_CASES])
def test_bounded_reads_parity_matrix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, label: str, clock_dt: datetime, tz_name: str) -> None:
    db_path = tmp_path / f"{label}.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, tz_name)

    start_only = (clock_dt.date() - timedelta(days=5)).isoformat()
    start_both = (clock_dt.date() - timedelta(days=20)).isoformat()
    end_both = (clock_dt.date() - timedelta(days=2)).isoformat()

    ranges: list[tuple[str, dict]] = [
        ("month", {}),
        ("30d", {}),
        ("7d", {}),
        ("24h", {}),
        ("custom", {"start": start_only}),
        ("custom", {"start": start_both, "end": end_both}),
        ("all", {}),
    ]

    for time_range, kwargs in ranges:
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        monkeypatch.setattr(aggregator, "_BOUNDED_READS", True)
        bounded = aggregator.get_tool_usage("all", time_range=time_range, include_cost_breakdown=True, **kwargs)

        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
        unbounded = aggregator.get_tool_usage("all", time_range=time_range, include_cost_breakdown=True, **kwargs)

        assert json.dumps(bounded, sort_keys=True) == json.dumps(unbounded, sort_keys=True), (
            f"Parity mismatch for {label} / {time_range} {kwargs}"
        )


def test_warm_month_then_all_matches_cold_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "warm.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    month_body = aggregator.get_tool_usage("all", time_range="month", include_cost_breakdown=True)
    assert month_body["summary"]["session_count"] > 0
    warm_all = aggregator.get_tool_usage("all", time_range="all", include_cost_breakdown=True)

    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
    cold_all = aggregator.get_tool_usage("all", time_range="all", include_cost_breakdown=True)

    assert json.dumps(warm_all, sort_keys=True) == json.dumps(cold_all, sort_keys=True)


def test_get_tool_sessions_parity_and_isolation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "sessions.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    # Warm a bounded month+defer snapshot first; it must NOT serve all-time Sessions or older custom range.
    aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"))
    for time_range, kwargs in [
        ("30d", {}),
        ("all", {}),
        ("custom", {"start": "2025-01-01", "end": "2026-03-15"}),
    ]:
        monkeypatch.setattr(aggregator, "_BOUNDED_READS", True)
        bounded = aggregator.get_tool_sessions("all", time_range=time_range, **kwargs)

        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
        unbounded = aggregator.get_tool_sessions("all", time_range=time_range, **kwargs)
        assert json.dumps(bounded, sort_keys=True) == json.dumps(unbounded, sort_keys=True)
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"))


def test_defer_shapes_and_ignored_ranges(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "defer.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    full_month = aggregator.get_tool_usage("all", time_range="month", include_cost_breakdown=True)
    assert "deferred" not in full_month

    for defer in (("heatmap",), ("comparison",), ("comparison", "heatmap")):
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        body = aggregator.get_tool_usage("all", time_range="month", include_cost_breakdown=True, defer=defer)
        assert body["deferred"] == sorted(defer)
        if "heatmap" in defer:
            assert "heatmap_daily" not in body
            assert "heatmap_by_model" not in body
            assert "heatmap_by_tool" not in body
            assert body["model_index"] == {
                m["key"]: {"tool": m["tool"], "model": m["model"]} for m in full_month["models"]
            }
        else:
            assert body["heatmap_daily"] == full_month["heatmap_daily"]
            assert body["heatmap_by_model"] == full_month["heatmap_by_model"]
            assert body["heatmap_by_tool"] == full_month["heatmap_by_tool"]
            assert body["model_index"] == full_month["model_index"]

        if "comparison" in defer:
            assert body["analytics"]["comparison"] is None
        else:
            assert body["analytics"]["comparison"] == full_month["analytics"]["comparison"]

        for key in (
            "tool", "timezone", "summary", "models", "timeline",
            "timeline_by_model", "timeline_by_tool", "hourly_timeline",
            "weekday_hour", "sessions", "unpriced_models", "time_range", "store",
        ):
            assert body[key] == full_month[key]
        for akey in (
            "window_start", "window_end", "active_days", "daily_calls",
            "avg_tokens_per_session", "avg_cost_per_session_usd",
            "peak_day", "top_sessions", "projected_30d_usd",
            "monthly_projection_usd", "projection_basis",
        ):
            assert body["analytics"][akey] == full_month["analytics"][akey]

    # Ignored for all and custom(start+end)
    for time_range, kwargs in [
        ("all", {}),
        ("custom", {"start": "2026-02-01", "end": "2026-03-10"}),
    ]:
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        ignored = aggregator.get_tool_usage("all", time_range=time_range, defer=("heatmap", "comparison"), **kwargs)
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        plain = aggregator.get_tool_usage("all", time_range=time_range, **kwargs)
        assert "deferred" not in ignored
        assert json.dumps(ignored, sort_keys=True) == json.dumps(plain, sort_keys=True)


def test_month_with_defer_fetches_fewer_sessions_than_full(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "fewer.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    fetched_deferred: list[str] = []
    real = StoreUsageSource.extract_sessions_by_ids

    def spy(self, stored_ids):
        fetched_deferred.extend(stored_ids)
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy)
    aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"))

    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    fetched_full: list[str] = []

    def spy_full(self, stored_ids):
        fetched_full.extend(stored_ids)
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy_full)
    monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
    aggregator.get_tool_usage("all", time_range="month")

    # Previous-month eventless, heatmap-only claude, and old-beyond-horizon must be skipped
    assert "codex:eventless-prev" not in fetched_deferred
    assert "claude-code:claude-heatmap" not in fetched_deferred
    assert "codex:old-beyond-horizon" not in fetched_deferred
    assert len(fetched_deferred) < len(fetched_full)


def test_month_history_reused_for_wider_heatmap_and_comparison(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    now = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
    db_path = tmp_path / "stages.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, now)
    _freeze_clock(monkeypatch, now, "UTC")
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)

    def month(defer=()):
        return aggregator.get_tool_usage(
            "all", time_range="month", include_sessions=False, include_cost_breakdown=True, defer=defer,
        )

    bill = month(("heatmap", "comparison"))
    with_heatmap = month(("comparison",))
    with_comparison = month()
    assert aggregate.call_count == 1
    assert bill["summary"] == with_heatmap["summary"] == with_comparison["summary"]
    assert any(row["call_count"] for row in with_heatmap["heatmap_daily"] if row["date"] < "2026-03-01")
    assert with_comparison["analytics"]["comparison"] is not None

    aggregator._SESSION_CACHE.clear()
    assert with_heatmap == month(("comparison",))
    aggregator._SESSION_CACHE.clear()
    assert with_comparison == month()


@pytest.mark.parametrize("change", ("write", "day"))
def test_heatmap_reused_when_month_comparison_widens_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str,
) -> None:
    now = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
    db_path = tmp_path / "heatmap-stages.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, now)
    _freeze_clock(monkeypatch, now, "UTC")
    build = Mock(wraps=aggregator._build_heatmap_daily)
    monkeypatch.setattr(aggregator, "_build_heatmap_daily", build)

    def month(defer=()):
        return aggregator.get_tool_usage(
            "all", time_range="month", include_sessions=False,
            include_cost_breakdown=True, defer=defer, now=now,
        )

    calendar = month(("comparison", "session_groups"))
    insights = month()
    for key in ("heatmap_daily", "heatmap_by_model", "heatmap_by_tool"):
        assert calendar[key] == insights[key]
    assert build.call_count == 1

    if change == "write":
        write_usage_sessions("codex", [
            UsageSession(
                id="added", tool="codex", model="gpt-6-luna", activity_at=now,
                usage=TokenUsage(input_tokens=100), call_count=1,
            ),
        ], db_path)
    else:
        now += timedelta(days=1)
    updated = month(("comparison", "session_groups"))
    assert build.call_count == 2
    assert updated["heatmap_daily"] != calendar["heatmap_daily"]


@pytest.mark.parametrize("change", ("write", "future-event", "month-rollover"))
def test_month_history_rebuilds_when_inputs_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str,
) -> None:
    now = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
    db_path = tmp_path / "changed.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, now)
    _freeze_clock(monkeypatch, now, "UTC")
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)

    def month(defer):
        return aggregator.get_tool_usage("all", time_range="month", defer=defer, now=now)

    bill = month(("heatmap", "comparison"))
    if change == "write":
        write_usage_sessions("codex", [
            UsageSession(
                id="added", tool="codex", model="gpt-6-luna", activity_at=now,
                usage=TokenUsage(input_tokens=100), call_count=1,
            ),
        ], db_path)
    elif change == "future-event":
        now += timedelta(days=5, minutes=1)
    else:
        now = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)

    widened = month(("comparison",))
    assert aggregate.call_count == 2
    assert widened["summary"]["total_tokens"] != bill["summary"]["total_tokens"]
    aggregator._SESSION_CACHE.clear()
    assert widened == month(("comparison",))


def test_month_history_with_no_usage_does_not_survive_clock_rewind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    now = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    db_path = tmp_path / "rewind.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _freeze_clock(monkeypatch, now, "UTC")
    write_usage_sessions("codex", [
        UsageSession(
            id="feb-only", tool="codex", model="gpt-6-luna", activity_at=now - timedelta(days=10),
            usage=TokenUsage(input_tokens=100), call_count=1,
        ),
    ], db_path)

    march = aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"), now=now)
    assert march["summary"]["total_tokens"] == 0
    february = aggregator.get_tool_usage(
        "all", time_range="month", defer=("comparison",), now=now - timedelta(days=1),
    )
    assert february["summary"]["total_tokens"] == 100


def test_invalid_defer_raises_value_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_path = tmp_path / "invalid.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    with pytest.raises(ValueError):
        aggregator.get_tool_usage("all", time_range="month", defer=("bogus",))
    with pytest.raises(ValueError):
        aggregator.get_tool_usage("all", time_range="all", defer=("bogus",))
    with pytest.raises(ValueError):
        aggregator.get_tool_usage("all", time_range="month", defer="heatmap")  # type: ignore[arg-type]


def test_store_write_mid_read_does_not_cache_stale_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "race.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    wrote = False
    real = StoreUsageSource.extract_sessions_by_ids

    def spy_and_write(self, stored_ids):
        nonlocal wrote
        result = real(self, stored_ids)
        if not wrote and self.key == "codex":
            wrote = True
            write_usage_sessions("codex", [
                UsageSession(
                    id="concurrent-new",
                    tool="codex",
                    provider="codex",
                    model="gpt-6-luna",
                    title="Concurrent",
                    created_at=clock_dt - timedelta(minutes=1),
                    activity_at=clock_dt - timedelta(minutes=1),
                    usage=TokenUsage(input_tokens=100, output_tokens=10, total_tokens=110),
                    events=[
                        UsageEvent(
                            timestamp=clock_dt - timedelta(minutes=1),
                            model="gpt-6-luna",
                            usage=TokenUsage(input_tokens=100, output_tokens=10, total_tokens=110),
                            event_id="conc-1",
                        ),
                    ],
                    call_count=1,
                ),
            ], db_path)
        return result

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy_and_write)
    aggregator.get_tool_usage("all", time_range="month")

    assert wrote is True
    assert len(aggregator._SESSION_CACHE) == 0

    after = aggregator.get_tool_usage("all", time_range="month")
    assert any(s["id"] == "concurrent-new" for s in after["sessions"])


def test_pricing_change_after_bounded_read_reprices_without_mixing_contexts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "reprice.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _freeze_clock(monkeypatch, clock_dt, "UTC")
    monkeypatch.setattr(PRICING_CATALOG, "_entries", dict(PRICING_CATALOG._entries))

    model = "bill-first-reprice-probe"
    write_usage_sessions("codex", [
        UsageSession(
            id="old-probe",
            tool="codex",
            provider="codex",
            model=model,
            created_at=clock_dt - timedelta(days=90),
            activity_at=clock_dt - timedelta(days=90),
            usage=TokenUsage(input_tokens=1_000_000, output_tokens=100_000, total_tokens=1_100_000),
            events=[
                UsageEvent(
                    timestamp=clock_dt - timedelta(days=90),
                    model=model,
                    usage=TokenUsage(input_tokens=1_000_000, output_tokens=100_000, total_tokens=1_100_000),
                    event_id="old-p-1",
                ),
            ],
            call_count=1,
        ),
        UsageSession(
            id="recent-probe",
            tool="codex",
            provider="codex",
            model=model,
            created_at=clock_dt - timedelta(days=1),
            activity_at=clock_dt - timedelta(days=1),
            usage=TokenUsage(input_tokens=1_000_000, output_tokens=100_000, total_tokens=1_100_000),
            events=[
                UsageEvent(
                    timestamp=clock_dt - timedelta(days=1),
                    model=model,
                    usage=TokenUsage(input_tokens=1_000_000, output_tokens=100_000, total_tokens=1_100_000),
                    event_id="rec-p-1",
                ),
            ],
            call_count=1,
        ),
    ], db_path)

    PRICING_CATALOG.register("codex", model, {"uncached_input": 1.0, "cached_input": 0.1, "output": 5.0})
    before = aggregator.get_tool_usage("codex", time_range="month")
    assert before["summary"]["cost_cached_usd"] == pytest.approx(1.5)

    PRICING_CATALOG.register("codex", model, {"uncached_input": 2.0, "cached_input": 0.2, "output": 10.0})
    after_month = aggregator.get_tool_usage("codex", time_range="month")
    assert after_month["summary"]["cost_cached_usd"] == pytest.approx(3.0)

    after_all = aggregator.get_tool_usage("codex", time_range="all")
    assert after_all["summary"]["cost_cached_usd"] == pytest.approx(6.0)


def test_legacy_schema_without_end_time_bounded_equals_full(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock_dt = datetime(2026, 12, 6, tzinfo=timezone.utc)
    db_path = tmp_path / "legacy-no-end.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _freeze_clock(monkeypatch, clock_dt, "UTC")
    write_usage_sessions("codex", [
        UsageSession(
            id="legacy", tool="codex", model="legacy-model",
            created_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
            usage=TokenUsage(input_tokens=1_000_000), call_count=0,
        ),
    ], db_path)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("ALTER TABLE sessions DROP COLUMN end_time")
        connection.execute(
            "UPDATE sessions SET timestamp=?, date='2026-10-01', created_at=NULL, "
            "start_time=NULL, activity_at=NULL, updated_at=?",
            ("2026-10-01T00:00:00+00:00", "2026-12-03T00:00:00+00:00"),
        )

    def month_tokens() -> int:
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        summary = aggregator.get_tool_usage(
            "codex", time_range="month", defer=("comparison", "heatmap"), now=clock_dt,
        )["summary"]
        return summary["total_tokens"]

    bounded = month_tokens()
    monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
    full = month_tokens()
    assert full == 1_000_000
    assert bounded == full


def test_get_tool_sessions_earliest_custom_date_falls_back_to_unbounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    clock_dt = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "earliest-custom.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    _seed_parity_fixture(db_path, clock_dt)
    _freeze_clock(monkeypatch, clock_dt, "UTC")

    monkeypatch.setattr(aggregator, "_BOUNDED_READS", True)
    bounded = aggregator.get_tool_sessions("all", time_range="custom", start="0001-01-01")

    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
    unbounded = aggregator.get_tool_sessions("all", time_range="custom", start="0001-01-01")

    assert bounded["total"] > 0
    assert len(bounded["sessions"]) > 0
    assert json.dumps(bounded, sort_keys=True) == json.dumps(unbounded, sort_keys=True)
