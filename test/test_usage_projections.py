"""Library summary and session-page contracts against the SQLite store."""

from __future__ import annotations

import json
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from src import usage_store
from src.parsers import aggregator, session_lineage
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions

NOW = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
RECENT = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)
TIE = datetime(2026, 9, 15, 6, tzinfo=timezone.utc)
CUSTOM_DATES = {"start": "2026-09-14", "end": "2026-09-16"}


def _session(
    tool: str,
    session_id: str,
    calls: list[tuple[datetime, float | None]],
    *,
    title: str | None = None,
    model: str = "gpt-6-luna",
    with_tokens: bool = True,
) -> UsageSession:
    def usage(count: int) -> TokenUsage:
        if not with_tokens:
            return TokenUsage()
        return TokenUsage(input_tokens=100 * count, output_tokens=10 * count, total_tokens=110 * count)

    events = [
        UsageEvent(
            timestamp=timestamp,
            model=model,
            usage=usage(1),
            event_id=f"{session_id}-{index}",
            cost=CostEstimate(reported_usd=cost, source="reported") if cost is not None else None,
        )
        for index, (timestamp, cost) in enumerate(calls)
    ]
    return UsageSession(
        id=session_id,
        tool=tool,
        model=model,
        title=title or session_id,
        created_at=calls[0][0],
        activity_at=calls[-1][0],
        events=events,
        usage=usage(len(events)),
        call_count=len(events),
    )


def test_cost_split_uses_selected_events_and_excludes_reported_cost(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    claude = _session("claude-code", "ttl-writes", [(TIE, None), (RECENT, 7.0)], model="claude-opus-4-6")
    claude.events[0].usage = TokenUsage(
        input_tokens=3_000_000, cached_input_tokens=2_000_000,
        output_tokens=250_000, reasoning_output_tokens=100_000,
        cache_write_tokens=1_000_000, cache_write_5m_tokens=250_000, cache_write_1h_tokens=500_000,
    )
    claude.usage = TokenUsage(
        input_tokens=3_000_100, cached_input_tokens=2_000_000,
        output_tokens=250_010, reasoning_output_tokens=100_000,
        cache_write_tokens=1_000_000, cache_write_5m_tokens=250_000, cache_write_1h_tokens=500_000,
    )
    codex = _session("codex", "priced-codex", [(TIE, None)])
    legacy_codex = _session("codex", "legacy-codex", [(TIE, None)])
    legacy_codex.events.clear()
    legacy_codex.usage = TokenUsage(input_tokens=300, cached_input_tokens=100, output_tokens=20)
    unpriced = _session("antigravity", "missing-price", [(TIE, None)], model="projection-test-model")
    write_usage_sessions("claude-code", [claude])
    write_usage_sessions("codex", [codex, legacy_codex])
    write_usage_sessions("antigravity", [unpriced])

    options = {"include_cost_breakdown": True, "include_sessions": False}
    claude_split = {"cache_read": 1.0, "cache_write": 8.125, "input": 5.0, "output": 6.25}
    selected = aggregator.get_tool_usage("claude-code", time_range="custom", **CUSTOM_DATES, **options)["summary"]
    assert selected["cost_split_usd"] == pytest.approx(claude_split)
    assert selected["cost_cached_usd"] == pytest.approx(sum(claude_split.values()), abs=1e-6)
    token_counts = ("cached_input", "cache_write", "uncached_input", "output")
    assert sum(selected[key] for key in token_counts) == selected["total_tokens"]

    codex_data = aggregator.get_tool_usage("codex", time_range="custom", **CUSTOM_DATES, **options)
    codex_split = codex_data["summary"]["cost_split_usd"]
    assert codex_split == pytest.approx({"cache_read": 0.000001, "cache_write": 0.0, "input": 0.00003, "output": 0.000015})
    unpriced_split = aggregator.get_tool_usage("antigravity", **options)["summary"]["cost_split_usd"]
    assert unpriced_split == dict.fromkeys(claude_split, 0.0)

    full = aggregator.get_tool_usage(**options)["summary"]
    assert full["cost_split_usd"] == pytest.approx({key: value + codex_split[key] for key, value in claude_split.items()})
    assert full["cost_cached_usd"] - sum(full["cost_split_usd"].values()) == pytest.approx(7.0, abs=1e-6)
    default = aggregator.get_tool_usage()
    assert "cost_split_usd" not in default["summary"]
    assert all("_cost_split_usd" not in session for session in default["sessions"])


@pytest.fixture
def seeded_store(monkeypatch):
    class Clock(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(aggregator, "datetime", Clock)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    write_usage_sessions("codex", [
        _session(
            "codex",
            f"session-{index:03}",
            [(RECENT - timedelta(minutes=index), 0.125)],
            title="Archive needle" if index == 119 else f"Recent {index}",
        )
        for index in range(120)
    ] + [
        _session("codex", "range-spanning", [
            (datetime(2026, 9, 13, 18, 29, tzinfo=timezone.utc), 0.1),
            (datetime(2026, 9, 13, 18, 30, tzinfo=timezone.utc), 0.2),
            (TIE, 0.3),
            (datetime(2026, 9, 16, 18, 30, tzinfo=timezone.utc), 0.4),
        ]),
        _session("codex", "range-tie", [(TIE, 0.25)]),
        _session("codex", "older", [(datetime(2026, 8, 20, tzinfo=timezone.utc), 0.125)]),
    ])
    write_usage_sessions("claude-code", [
        _session("claude-code", "claude-recent", [(RECENT + timedelta(minutes=1), 0.5)]),
        _session("claude-code", "claude-tie", [(TIE, 0.25)]),
    ])
    write_usage_sessions("antigravity", [
        _session("antigravity", "unpriced", [(RECENT - timedelta(minutes=5), None)], model="projection-test-model"),
    ])
    return Clock


@pytest.mark.parametrize(("time_range", "dates", "group_order"), [
    ("all", {}, [("antigravity", ""), ("claude-code", "claude"), ("codex", "")]),
    ("7d", {}, [("claude-code", "claude"), ("antigravity", ""), ("codex", "")]),
    ("custom", CUSTOM_DATES, [("claude-code", "claude"), ("codex", "")]),
])
def test_summary_matches_full_except_session_projection(monkeypatch, seeded_store, time_range, dates, group_order):
    read = Mock(wraps=aggregator._read_priced_sessions)
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    copy = Mock(wraps=aggregator.deepcopy)
    monkeypatch.setattr(aggregator, "_read_priced_sessions", read)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    monkeypatch.setattr(aggregator, "deepcopy", copy)

    summary = aggregator.get_tool_usage(time_range=time_range, include_sessions=False, **dates)
    (response_copy,) = [call.args[0] for call in copy.call_args_list if "summary" in call.args[0]]
    assert "sessions" not in response_copy
    full = aggregator.get_tool_usage(time_range=time_range, **dates)

    assert "sessions" not in summary
    assert "tool_costs" not in full
    assert {key: value for key, value in summary.items() if key != "tool_costs"} == {
        key: value for key, value in full.items() if key != "sessions"
    }
    assert summary["analytics"]["top_sessions"]
    assert [(row["tool"], row["provider"]) for row in summary["tool_costs"]] == group_order
    for row in summary["tool_costs"]:
        assert type(row["cost_cached_usd"]) is float
        assert type(row["total_tokens"]) is int
        assert row["total_tokens"] == sum(
            session["total_tokens"] for session in full["sessions"]
            if (session["tool"], session.get("provider", "")) == (row["tool"], row["provider"])
        )
        assert row["cost_cached_usd"] == sum(
            session["cost_cached_usd"] for session in full["sessions"]
            if (session["tool"], session.get("provider", "")) == (row["tool"], row["provider"])
        )
    assert sum(row["total_tokens"] for row in summary["tool_costs"]) == summary["summary"]["total_tokens"]

    assert json.dumps(aggregator.get_tool_usage(time_range=time_range, include_sessions=True, **dates)) == json.dumps(full)
    full_key = aggregator.usage_cache_key(time_range=time_range, **dates)
    summary_key = aggregator.usage_cache_key(time_range=time_range, include_sessions=False, **dates)
    assert full_key is not None and summary_key is not None
    assert full_key.view != summary_key.view
    assert full_key.store == summary_key.store
    read.assert_called_once()

    seeded_store.current += timedelta(minutes=1)
    after = aggregator.get_tool_usage(time_range=time_range, include_sessions=False, **dates)
    assert after["tool_costs"] == summary["tool_costs"]
    aggregate.assert_called_once()
    if time_range != "custom":
        assert after["analytics"]["window_end"] != summary["analytics"]["window_end"]


@pytest.mark.parametrize("standalone_costs", [(), (8, 6, 5, 4, 3)], ids=["one-group", "top-five-groups"])
def test_insights_averages_and_ranks_grouped_sessions(monkeypatch, standalone_costs):
    driver = ("codex", "driver")
    claude_child = ("claude-code", "claude-child")
    codex_child = ("codex", "codex-child")
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or NOW)
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: {
        claude_child: driver,
        codex_child: driver,
    })
    monkeypatch.setattr(usage_store, "read_session_identities", lambda _: {})
    write_usage_sessions("codex", [
        _session(*driver, [(TIE, 1.25)], title="Driver session"),
        _session(*codex_child, [(RECENT, 3.75)]),
        *[_session("codex", f"standalone-{cost}", [(RECENT, cost)]) for cost in standalone_costs],
    ])
    write_usage_sessions("claude-code", [_session(*claude_child, [(RECENT, 2.0)], model="claude-opus-4-6")])

    analytics = aggregator.get_tool_usage(include_sessions=False, now=NOW)["analytics"]

    group_count = 1 + len(standalone_costs)
    assert analytics["avg_cost_per_session_usd"] == round((7 + sum(standalone_costs)) / group_count, 6)
    assert analytics["avg_tokens_per_session"] == round((3 + len(standalone_costs)) * 110 / group_count, 2)
    top_sessions = analytics["top_sessions"]
    assert [row["id"] for row in top_sessions] == (
        ["standalone-8", "driver", "standalone-6", "standalone-5", "standalone-4"]
        if standalone_costs else ["driver"]
    )
    group = next(row for row in top_sessions if row["id"] == "driver")
    assert (group["title"], group["tool"], group["model"]) == ("Driver session", "codex", "gpt-6-luna")
    assert (group["cost_cached_usd"], group["total_tokens"], group["call_count"]) == (7, 330, 3)
    assert group["cost_available"] is True
    assert group["pricing_status"] == group["cost_source"] == "unknown"

    grouped_page = aggregator.get_tool_sessions(time_range="all", grouped=True)
    sessions_group = next(row for row in grouped_page["sessions"] if row["id"] == "driver")
    assert group["breakdown"] == sessions_group["breakdown"]
    assert [(row["title"], row["tool"], row["cost_cached_usd"]) for row in group["breakdown"]] == [
        ("Driver", "codex", 1.25),
        ("Claude subagents", "claude-code", 2.0),
        ("Codex subagents", "codex", 3.75),
    ]
    assert all(row["breakdown"] == [] for row in top_sessions if row["id"] != "driver")


def test_insights_preserves_partial_cost_for_grouped_sessions(monkeypatch):
    driver = ("codex", "driver")
    priced_child = ("codex", "priced-child")
    unpriced_child = ("codex", "unpriced-child")
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: {
        priced_child: driver,
        unpriced_child: driver,
    })
    monkeypatch.setattr(usage_store, "read_session_identities", lambda _: {})
    write_usage_sessions("codex", [
        _session(*driver, [(TIE, 1.25)]),
        _session(*priced_child, [(RECENT, 3.75)]),
        _session(*unpriced_child, [(RECENT, None)], model="unknown-fantasy-model"),
    ])

    [group] = aggregator.get_tool_usage(include_sessions=False, now=NOW)["analytics"]["top_sessions"]

    assert group["id"] == "driver"
    subagents = next(row for row in group["breakdown"] if row["title"] == "Codex subagents")
    assert subagents["cost_partial"] is True
    assert group["cost_partial"] is True


def test_insights_preserves_standalone_session_pricing_provenance(monkeypatch):
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: {})
    monkeypatch.setattr(usage_store, "read_session_identities", lambda _: {})
    write_usage_sessions("codex", [_session("codex", "standalone", [(RECENT, 1.25)])])

    [session] = aggregator.get_tool_usage(include_sessions=False, now=NOW)["analytics"]["top_sessions"]

    assert session["breakdown"] == []
    assert (session["pricing_status"], session["cost_source"]) == ("reported", "reported")


def test_insights_refreshes_grouping_for_cached_custom_range(monkeypatch):
    driver = ("codex", "driver")
    child = ("codex", "child")
    parents = {}
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: parents)
    write_usage_sessions("codex", [
        _session(*driver, [(TIE, 1.0)]),
        _session(*child, [(TIE, 2.0)]),
        _session("codex", "outside-range", [(RECENT, 5.0)]),
    ])
    options = {"time_range": "custom", "include_sessions": False, "now": NOW, **CUSTOM_DATES}

    before = aggregator.get_tool_usage(**options)["analytics"]
    assert before["avg_cost_per_session_usd"] == 1.5
    assert before["avg_tokens_per_session"] == 110
    assert [row["id"] for row in before["top_sessions"]] == ["child", "driver"]

    parents[child] = driver
    after = aggregator.get_tool_usage(**options)["analytics"]

    assert after["avg_cost_per_session_usd"] == 3.0
    assert after["avg_tokens_per_session"] == 220
    [group] = after["top_sessions"]
    assert (group["id"], group["cost_cached_usd"], group["total_tokens"]) == ("driver", 3.0, 220)


@pytest.mark.parametrize("failing_lookup", ["parents", "identities"])
def test_insights_falls_back_to_raw_sessions_when_lineage_lookup_fails(monkeypatch, failing_lookup):
    fail = Mock(side_effect=OSError("Lineage data unavailable"))
    driver = ("codex", "driver")
    child = ("codex", "child")
    intermediate = ("codex", "inactive-intermediate")
    monkeypatch.setattr(session_lineage, "read_session_parents", (
        fail if failing_lookup == "parents" else lambda: {child: intermediate, intermediate: driver}
    ))
    monkeypatch.setattr(usage_store, "read_session_identities", fail)
    write_usage_sessions("codex", [
        _session(*driver, [(TIE, 1.0)]),
        _session(*child, [(RECENT, 2.0)]),
    ])

    analytics = aggregator.get_tool_usage(include_sessions=False, now=NOW)["analytics"]

    fail.assert_called_once()
    assert analytics["avg_cost_per_session_usd"] == 1.5
    assert analytics["avg_tokens_per_session"] == 110
    assert [(row["id"], row["cost_cached_usd"], row["breakdown"]) for row in analytics["top_sessions"]] == [
        ("child", 2.0, []),
        ("driver", 1.0, []),
    ]


def test_comparison_projects_previous_model_contributions(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    start = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
    write_usage_sessions("codex", [
        _session("codex", "previous-a", [(start, 1.25)], model="gpt-5.6-sol"),
        _session("codex", "previous-c", [(start, 2.50)], model="gpt-5.6-terra"),
        _session("codex", "current-a", [(TIE, 3.75)], model="gpt-5.6-sol"),
        _session("codex", "current-b", [(TIE, 5.00)], model="gpt-6-luna"),
    ])
    result = aggregator.get_tool_usage("codex", time_range="custom", **CUSTOM_DATES)
    previous = result["analytics"]["comparison"]["previous"]
    expected = aggregator.get_tool_usage("codex", time_range="custom", start="2026-09-11", end="2026-09-13")
    assert previous["models"] == [
        {"key": row["key"], "model": row["model"], "tool": row["tool"],
         "cost_cached_usd": row["est_cost_cached_usd"], "total_tokens": row["total_tokens"],
         "call_count": row["call_count"], "tools": row["tools"]}
        for row in sorted(expected["models"], key=lambda row: -row["est_cost_cached_usd"])
    ]
    models = {row["model"]: row for row in previous["models"]}
    assert set(models) == {"gpt-5.6-sol", "gpt-5.6-terra"}
    assert models["gpt-5.6-sol"]["cost_cached_usd"] == 1.25
    assert models["gpt-5.6-terra"]["cost_cached_usd"] == 2.50
    assert round(sum(row["cost_cached_usd"] for row in models.values()), 2) == round(previous["cost_cached_usd"], 2)
    assert sum(row["total_tokens"] for row in models.values()) == previous["total_tokens"]
    assert aggregator.get_tool_usage("codex", time_range="all")["analytics"]["comparison"] is None


@pytest.mark.parametrize("period", ["current", "previous"])
def test_model_rows_break_down_shared_usage_by_tool(monkeypatch, period):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    prior = TIE - timedelta(days=3)
    model = "claude-sonnet-5-5"
    for tool, cost in [("claude-code", 0.1250004), ("antigravity", 0.2500004)]:
        calls = 2 if tool == "antigravity" else 1
        write_usage_sessions(tool, [
            _session(tool, tool + "-current", [(TIE, cost)] * calls, model=model),
            _session(tool, tool + "-previous", [(prior, cost)] * calls, model=model),
        ])

    result = aggregator.get_tool_usage(time_range="custom", include_sessions=False, **CUSTOM_DATES)
    if period == "current":
        (row,) = result["models"]
        row_cost = row["est_cost_cached_usd"]
    else:
        (row,) = result["analytics"]["comparison"]["previous"]["models"]
        row_cost = row["cost_cached_usd"]

    assert row["tool"] == "all"
    assert row["tools"] == [
        {"tool": "antigravity", "total_tokens": 220, "cost_cached_usd": 0.500001, "call_count": 2},
        {"tool": "claude-code", "total_tokens": 110, "cost_cached_usd": 0.125, "call_count": 1},
    ]
    assert sum(share["total_tokens"] for share in row["tools"]) == row["total_tokens"]
    assert sum(share["call_count"] for share in row["tools"]) == row["call_count"]
    assert sum(share["cost_cached_usd"] for share in row["tools"]) == pytest.approx(row_cost, abs=1e-12)


@pytest.mark.parametrize(("time_range", "dates"), [("all", {}), ("7d", {}), ("custom", CUSTOM_DATES)])
def test_daily_tool_series_align_and_sum_to_period_totals(seeded_store, time_range, dates):
    payload = aggregator.get_tool_usage(time_range=time_range, include_sessions=False, **dates)
    for daily_name, series_name in [("timeline", "timeline_by_tool"), ("heatmap_daily", "heatmap_by_tool")]:
        daily, series = payload[daily_name], payload[series_name]
        assert series
        for cells in series.values():
            assert len(cells) == len(daily)
            assert all(set(cell) == {"total_tokens", "call_count", "cost_cached_usd"} for cell in cells)
        for index, day in enumerate(daily):
            assert sum(cells[index]["total_tokens"] for cells in series.values()) == day["total_tokens"]
            assert sum(cells[index]["call_count"] for cells in series.values()) == day["call_count"]
            assert sum(cells[index]["cost_cached_usd"] for cells in series.values()) == pytest.approx(
                day["cost_cached_usd"], abs=1e-6, rel=0,
            )


def test_comparison_keeps_previous_models_with_calls_only(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    start = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
    write_usage_sessions("codex", [
        _session("codex", "call-only", [(start, 0.0)], with_tokens=False),
        _session("codex", "paid-call", [(TIE, 2.0)]),
    ])

    result = aggregator.get_tool_usage("codex", time_range="custom", include_sessions=False, **CUSTOM_DATES)
    previous = result["analytics"]["comparison"]["previous"]
    assert previous["call_count"] == 1
    assert previous["models"] == [{
        "key": result["models"][0]["key"], "model": "gpt-6-luna", "tool": "codex",
        "cost_cached_usd": 0.0, "total_tokens": 0, "call_count": 1,
        "tools": [{"tool": "codex", "cost_cached_usd": 0.0, "total_tokens": 0, "call_count": 1}],
    }]


def test_rolling_projection_caches_each_window_until_membership_changes(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "America/New_York")
    current = datetime(2026, 11, 1, 5, tzinfo=timezone.utc)
    previous_cutoff = current - timedelta(days=14)
    cutoff = current - timedelta(days=7)
    sessions = [
        aggregator._serialize_extracted_session(_session("codex", label, [(instant, 0.125)]))
        for label, instant in [
            ("previous-edge", previous_cutoff + timedelta(seconds=15)),
            ("current-edge", cutoff + timedelta(seconds=45)),
            ("keep-current", current - timedelta(hours=6)),
            ("future", current + timedelta(minutes=3)),
        ]
    ]
    snapshot = aggregator._PricedSessions(sessions)
    raw = {"tool": "codex", "sessions": sessions}
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    comparison = Mock(wraps=aggregator._previous_summary)
    heatmap = Mock(wraps=aggregator._build_heatmap_daily)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    monkeypatch.setattr(aggregator, "_previous_summary", comparison)
    monkeypatch.setattr(aggregator, "_build_heatmap_daily", heatmap)

    def usage(offset):
        return aggregator._filter_usage_data(raw, "7d", current + offset, snapshot=snapshot)

    first = usage(timedelta(0))
    assert first["summary"]["call_count"] == 2
    assert first["analytics"]["comparison"]["previous"]["call_count"] == 1
    first["heatmap_daily"][-1]["call_count"] = 999
    first["analytics"]["comparison"]["previous"]["call_count"] = 999
    first["analytics"]["comparison"]["previous"]["models"][0]["total_tokens"] = 999
    first["models"][0]["call_count"] = 999

    stable = usage(timedelta(seconds=10))
    assert stable["analytics"]["window_end"] != first["analytics"]["window_end"]
    assert stable["heatmap_daily"][-1]["call_count"] == 1  # future call on the same day
    assert stable["analytics"]["comparison"]["previous"]["call_count"] == 1
    assert stable["analytics"]["comparison"]["previous"]["models"][0]["total_tokens"] == 110
    assert stable["models"][0]["call_count"] == 2
    aggregate.assert_called_once()
    comparison.assert_called_once()
    heatmap.assert_called_once()

    previous_expired = usage(timedelta(seconds=20))
    assert previous_expired["summary"]["call_count"] == 2
    assert previous_expired["analytics"]["comparison"]["previous"]["call_count"] == 0
    aggregate.assert_called_once()
    assert comparison.call_count == 2

    edge_included = usage(timedelta(seconds=45))
    assert edge_included["summary"]["call_count"] == 2
    aggregate.assert_called_once()
    edge_expired = usage(timedelta(seconds=46))
    assert edge_expired["summary"]["call_count"] == 1
    assert edge_expired["analytics"]["comparison"]["previous"]["call_count"] == 1
    assert aggregate.call_count == 2

    for offset in (timedelta(minutes=3), timedelta(minutes=65), timedelta(days=1), timedelta(days=-14)):
        assert usage(offset) == aggregator._filter_usage_data(raw, "7d", current + offset)


def test_month_comparison_and_projection_on_dec_12_and_model_totals(monkeypatch):
    tz = ZoneInfo("Asia/Kolkata")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 12, 12, 10, 23, 36, tzinfo=tz)
    write_usage_sessions("codex", [
        _session("codex", "oct-late", [(datetime(2026, 10, 31, 23, 59, 59, tzinfo=tz), 9.0)], model="gpt-5.6-sol"),
        _session("codex", "nov-start", [(datetime(2026, 11, 1, 0, 0, 0, tzinfo=tz), 1.5)], model="gpt-5.6-sol"),
        _session(
            "codex",
            "nov-mtd-edge",
            [
                (datetime(2026, 11, 12, 10, 23, 35, tzinfo=tz), 2.5),
                (datetime(2026, 11, 12, 10, 23, 36, tzinfo=tz), 5.0),
            ],
            model="gpt-5.6-terra",
        ),
        _session("codex", "nov-late-only", [(datetime(2026, 11, 25, 14, 0, 0, tzinfo=tz), 10.0)], model="gpt-6-luna"),
        _session("codex", "dec-current", [
            (datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz), 3.0),
            (datetime(2026, 12, 12, 10, 23, 36, tzinfo=tz), 6.0),
        ], model="gpt-5.6-sol"),
    ])

    result = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=now)
    analytics = result["analytics"]
    elapsed_days = (now.astimezone(timezone.utc) - datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)).total_seconds() / 86400.0
    expected_dec_30d = round(9.0 / elapsed_days * 30.0, 6)
    expected_dec_projection = round(9.0 / elapsed_days * 31.0, 6)
    assert analytics["projection_basis"] == "current_month_run_rate"
    assert analytics["projection_days"] == 31
    assert analytics["projected_30d_usd"] == expected_dec_30d
    assert analytics["monthly_projection_usd"] == expected_dec_projection

    comparison = analytics["comparison"]
    assert comparison["label"] == "previous calendar month to date"
    assert comparison["current"] == {
        "total_tokens": 220,
        "cost_cached_usd": 9.0,
        "call_count": 2,
        "session_count": 1,
        "cost_per_session_usd": 9.0,
        "start_date": "2026-12-01",
        "end_date": "2026-12-12",
    }
    previous = comparison["previous"]
    assert previous["cost_cached_usd"] == 4.0
    assert previous["total_tokens"] == 220
    assert previous["call_count"] == 2
    assert previous["session_count"] == 2
    assert previous["cost_per_session_usd"] == 2.0
    assert previous["start_date"] == "2026-11-01"
    assert previous["end_date"] == "2026-11-12"
    assert comparison["delta"] == {
        "total_tokens": 0,
        "cost_cached_usd": 5.0,
        "call_count": 0,
        "session_count": -1,
        "cost_per_session_usd": 7.0,
    }
    assert comparison["change_pct"] == {
        "total_tokens": 0.0,
        "cost_cached_usd": 125.0,
        "call_count": 0.0,
        "session_count": -50.0,
        "cost_per_session_usd": 350.0,
    }

    models = {row["model"]: row for row in previous["models"]}
    assert set(models) == {"gpt-5.6-sol", "gpt-5.6-terra"}
    assert models["gpt-5.6-sol"]["cost_cached_usd"] == 1.5
    assert models["gpt-5.6-terra"]["cost_cached_usd"] == 2.5
    assert round(sum(row["cost_cached_usd"] for row in previous["models"]), 6) == previous["cost_cached_usd"]
    assert sum(row["total_tokens"] for row in previous["models"]) == previous["total_tokens"]
    assert sum(row["call_count"] for row in previous["models"]) == previous["call_count"]

    # Advancing past the prior-month matching wall time invalidates the rolling month comparison cache.
    later = aggregator.get_tool_usage(
        "codex", time_range="month", include_sessions=False, now=now + timedelta(seconds=1),
    )
    later_prev = later["analytics"]["comparison"]["previous"]
    assert later_prev["cost_cached_usd"] == 9.0
    assert later_prev["call_count"] == 3
    assert later_prev["total_tokens"] == 330


def test_month_comparison_and_projection_year_boundary(monkeypatch):
    tz = ZoneInfo("Asia/Kolkata")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 1, 15, 9, 15, 0, tzinfo=tz)
    write_usage_sessions("codex", [
        _session("codex", "nov-end", [(datetime(2025, 11, 30, 23, 59, 59, tzinfo=tz), 4.0)]),
        _session("codex", "dec-start", [(datetime(2025, 12, 1, 0, 0, 0, tzinfo=tz), 1.25)]),
        _session("codex", "dec-before", [(datetime(2025, 12, 15, 9, 14, 59, tzinfo=tz), 2.75)]),
        _session("codex", "dec-exact", [(datetime(2025, 12, 15, 9, 15, 0, tzinfo=tz), 7.0)]),
        _session("codex", "dec-late", [(datetime(2025, 12, 25, 12, 0, 0, tzinfo=tz), 8.0)]),
        _session("codex", "jan-current", [(datetime(2026, 1, 10, 12, 0, 0, tzinfo=tz), 6.0)]),
    ])

    result = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=now)
    previous = result["analytics"]["comparison"]["previous"]
    assert previous["cost_cached_usd"] == 4.0
    assert previous["total_tokens"] == 220
    assert previous["call_count"] == 2
    assert previous["session_count"] == 2
    assert previous["cost_per_session_usd"] == 2.0
    assert previous["start_date"] == "2025-12-01"
    assert previous["end_date"] == "2025-12-15"

    elapsed_days = (now.astimezone(timezone.utc) - datetime(2026, 1, 1, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)).total_seconds() / 86400.0
    expected_30d = round(6.0 / elapsed_days * 30.0, 6)
    expected = round(6.0 / elapsed_days * 31.0, 6)
    assert result["analytics"]["projection_days"] == 31
    assert result["analytics"]["projected_30d_usd"] == expected_30d
    assert result["analytics"]["monthly_projection_usd"] == expected


@pytest.mark.parametrize(("now", "feb_days", "included_ts", "excluded_ts"), [
    (
        datetime(2024, 3, 29, 12, 0, 0, tzinfo=timezone.utc),
        29,
        datetime(2024, 2, 29, 11, 59, 59, tzinfo=timezone.utc),
        datetime(2024, 2, 29, 12, 0, 0, tzinfo=timezone.utc),
    ),
    (
        datetime(2024, 3, 30, 12, 0, 0, tzinfo=timezone.utc),
        29,
        datetime(2024, 2, 29, 23, 59, 59, tzinfo=timezone.utc),
        datetime(2024, 3, 1, 0, 0, 0, tzinfo=timezone.utc),
    ),
    (
        datetime(2026, 3, 29, 12, 0, 0, tzinfo=timezone.utc),
        28,
        datetime(2026, 2, 28, 23, 59, 59, tzinfo=timezone.utc),
        datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc),
    ),
])
def test_month_comparison_and_projection_leap_and_non_leap_feb(monkeypatch, now, feb_days, included_ts, excluded_ts):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    feb_mid = datetime(now.year, 2, 15, 12, 0, 0, tzinfo=timezone.utc)
    feb_start = datetime(now.year, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
    write_usage_sessions("codex", [
        _session("codex", "feb-start", [(feb_start, 1.0)]),
        _session("codex", "feb-edge-in", [(included_ts, 2.0)]),
        _session("codex", "edge-out", [(excluded_ts, 5.0)]),
    ])

    feb_result = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=feb_mid)
    feb_elapsed = (feb_mid - feb_start).total_seconds() / 86400.0
    expected_feb_30d = round(1.0 / feb_elapsed * 30.0, 6)
    expected_feb = round(1.0 / feb_elapsed * feb_days, 6)
    assert monthrange(now.year, 2)[1] == feb_days
    assert feb_result["analytics"]["projection_days"] == feb_days
    assert feb_result["analytics"]["projected_30d_usd"] == expected_feb_30d
    assert feb_result["analytics"]["monthly_projection_usd"] == expected_feb

    mar_result = aggregator.get_tool_usage("codex", time_range="month", include_sessions=False, now=now)
    previous = mar_result["analytics"]["comparison"]["previous"]
    assert previous["cost_cached_usd"] == 3.0
    assert previous["call_count"] == 2
    assert previous["start_date"] == f"{now.year}-02-01"
    assert previous["end_date"] == f"{now.year}-02-{feb_days:02d}"
    assert mar_result["analytics"]["projection_days"] == 31


def test_month_comparison_caps_at_shorter_prior_month_end_exclusive(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    write_usage_sessions("codex", [
        _session("codex", "apr-start", [(datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc), 1.0)]),
        _session("codex", "apr-30-early", [(datetime(2026, 4, 30, 15, 59, 59, tzinfo=timezone.utc), 2.0)]),
        _session("codex", "apr-30-late", [(datetime(2026, 4, 30, 23, 59, 59, tzinfo=timezone.utc), 4.0)]),
        _session("codex", "may-start", [(datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc), 3.0)]),
    ])

    may_30 = aggregator.get_tool_usage(
        "codex", time_range="month", include_sessions=False, now=datetime(2026, 5, 30, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert may_30["analytics"]["comparison"]["previous"]["cost_cached_usd"] == 3.0
    assert may_30["analytics"]["comparison"]["previous"]["call_count"] == 2
    assert may_30["analytics"]["comparison"]["previous"]["start_date"] == "2026-04-01"
    assert may_30["analytics"]["comparison"]["previous"]["end_date"] == "2026-04-30"

    may_31_now = datetime(2026, 5, 31, 16, 0, 0, tzinfo=timezone.utc)
    may_31 = aggregator.get_tool_usage(
        "codex", time_range="month", include_sessions=False, now=may_31_now,
    )
    assert may_31["analytics"]["comparison"]["previous"]["cost_cached_usd"] == 7.0
    assert may_31["analytics"]["comparison"]["previous"]["call_count"] == 3
    assert may_31["analytics"]["comparison"]["previous"]["start_date"] == "2026-04-01"
    assert may_31["analytics"]["comparison"]["previous"]["end_date"] == "2026-04-30"
    elapsed_days = (may_31_now - datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)).total_seconds() / 86400.0
    expected_may_30d = round(3.0 / elapsed_days * 30.0, 6)
    expected_may = round(3.0 / elapsed_days * 31.0, 6)
    assert may_31["analytics"]["projection_days"] == 31
    assert may_31["analytics"]["projected_30d_usd"] == expected_may_30d
    assert may_31["analytics"]["monthly_projection_usd"] == expected_may


def test_non_month_ranges_keep_rolling_comparison_and_30d_projection(monkeypatch):
    tz = ZoneInfo("Asia/Kolkata")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 12, 12, 10, 23, 36, tzinfo=tz)
    write_usage_sessions("codex", [
        _session("codex", "before-60d", [(now - timedelta(days=60, seconds=1), 9.0)]),
        _session("codex", "prev-30d-oct", [(now - timedelta(days=45), 2.0)]),
        _session("codex", "prev-7d", [(now - timedelta(days=10), 1.5)]),
        _session("codex", "prev-24h", [(now - timedelta(hours=36), 0.5)]),
        _session("codex", "curr-24h", [(now - timedelta(hours=6), 1.0)]),
    ])

    for time_range, period_days, expected_current, expected_previous in [
        ("30d", 30.0, 3.0, 2.0),
        ("7d", 7.0, 1.5, 1.5),
        ("24h", 1.0, 1.0, 0.5),
    ]:
        payload = aggregator.get_tool_usage("codex", time_range=time_range, include_sessions=False, now=now)
        analytics = payload["analytics"]
        expected_proj = round(expected_current / period_days * 30.0, 6)
        assert analytics["projection_basis"] == f"{time_range}_run_rate"
        assert analytics["projection_days"] == 30
        assert analytics["projected_30d_usd"] == expected_proj
        assert analytics["monthly_projection_usd"] == expected_proj
        assert analytics["comparison"]["previous"]["cost_cached_usd"] == expected_previous

    custom = aggregator.get_tool_usage(
        "codex", time_range="custom", start="2026-12-01", end="2026-12-10", include_sessions=False, now=now,
    )
    custom_days = (
        datetime(2026, 12, 10, 23, 59, 59, 999999, tzinfo=tz).astimezone(timezone.utc)
        - datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    ).total_seconds() / 86400.0
    expected_custom = round(2.0 / custom_days * 30.0, 6)
    assert custom["analytics"]["projection_basis"] == "custom_run_rate"
    assert custom["analytics"]["projection_days"] == 30
    assert custom["analytics"]["projected_30d_usd"] == expected_custom
    assert custom["analytics"]["monthly_projection_usd"] == expected_custom
    assert custom["analytics"]["comparison"]["previous"]["cost_cached_usd"] == 0.0

    all_time = aggregator.get_tool_usage("codex", time_range="all", include_sessions=False, now=now)
    span_days = max(((now - timedelta(seconds=0)) - (now - timedelta(days=60, seconds=1))).total_seconds() / 86400.0, 1.0)
    expected_all = round(14.0 / span_days * 30.0, 6)
    assert all_time["analytics"]["projection_basis"] == "all_run_rate"
    assert all_time["analytics"]["projection_days"] == 30
    assert all_time["analytics"]["projected_30d_usd"] == expected_all
    assert all_time["analytics"]["monthly_projection_usd"] == expected_all
    assert all_time["analytics"]["comparison"] is None


def test_sessions_search_matches_beyond_first_page(seeded_store):
    first = aggregator.get_tool_sessions("openai-codex")
    assert first["tool"] == "codex"
    assert first["time_range"] == "30d"
    assert first["timezone"] == "Asia/Kolkata"
    assert first["total"] == 122
    assert len(first["sessions"]) == first["limit"] == 100
    assert "session-119" not in {row["id"] for row in first["sessions"]}

    for query in ("  aRcHiVe nEEDLE  ", "SESSION-119"):
        found = aggregator.get_tool_sessions("codex", q=query, limit=1)
        assert found["total"] == 1
        assert [row["id"] for row in found["sessions"]] == ["session-119"]

    second_match = aggregator.get_tool_sessions(q=" CLAUDE-CODE ", offset=1, limit=1)
    assert second_match["total"] == 2
    assert (second_match["offset"], second_match["limit"]) == (1, 1)
    assert [row["id"] for row in second_match["sessions"]] == ["claude-tie"]
    by_model = aggregator.get_tool_sessions(q="TEST-MODEL")
    assert [row["id"] for row in by_model["sessions"]] == ["unpriced"]


def test_sessions_page_matches_full_custom_slice_and_order(seeded_store):
    full = aggregator.get_tool_usage(time_range="custom", **CUSTOM_DATES)
    page = aggregator.get_tool_sessions(time_range="CUSTOM", offset=1, limit=2, **CUSTOM_DATES)

    assert set(page) == {"tool", "time_range", "timezone", "sessions", "total", "offset", "limit"}
    assert page["time_range"] == full["time_range"] == "custom"
    assert page["timezone"] == full["timezone"] == "Asia/Kolkata"
    assert page["total"] == len(full["sessions"]) == 3
    assert page["sessions"] == full["sessions"][1:3]
    assert [session["id"] for session in full["sessions"]] == ["claude-tie", "range-spanning", "range-tie"]
    spanning, tied = page["sessions"]
    assert spanning["activity_at"] == tied["activity_at"] == "2026-09-15T11:30:00+05:30"
    assert spanning["call_count"] == 2
    assert spanning["cost_cached_usd"] == 0.5
    assert not {"usage_events", "_usage_bounds"} & spanning.keys()


def test_sessions_page_skips_dashboard_aggregation(monkeypatch, seeded_store):
    aggregate = Mock(side_effect=AssertionError("Session pages must skip dashboard aggregation"))
    copy = Mock(wraps=aggregator.deepcopy)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    monkeypatch.setattr(aggregator, "deepcopy", copy)

    page = aggregator.get_tool_sessions(time_range="all", limit=2)
    assert page["total"] == 126
    aggregate.assert_not_called()
    assert copy.call_count == 2
    for call in copy.call_args_list:
        assert not {"usage_events", "_usage_bounds"} & call.args[0].keys()
    page["sessions"][0]["metadata"]["page_test"] = "mutated"
    fresh = aggregator.get_tool_sessions(time_range="all", limit=1)
    assert "page_test" not in fresh["sessions"][0]["metadata"]


@pytest.fixture
def two_store_sources(monkeypatch):
    from src.parsers.store_source import claude_store_source, codex_store_source

    write_usage_sessions("codex", [_session("codex", "codex-1", [(RECENT, None)], model="gpt-6-luna")])
    write_usage_sessions("claude-code", [_session("claude-code", "claude-1", [(RECENT, None)], model="claude-test-model")])
    monkeypatch.setattr(aggregator, "_SESSION_ENTRY_CACHE", {})
    catalog = aggregator.PRICING_CATALOG
    monkeypatch.setattr(catalog, "_version", catalog._version)  # restored after the test
    return [codex_store_source(), claude_store_source()]


def _bump_catalog() -> None:
    aggregator.PRICING_CATALOG._version += 1


def test_incremental_read_accepts_the_last_allowed_repricing_pass(monkeypatch, two_store_sources):
    fetches = Mock(wraps=aggregator._fetch_stale_sessions)
    monkeypatch.setattr(aggregator, "_fetch_stale_sessions", fetches)
    real_apply = aggregator.apply_used_model_rates

    def apply(models):
        real_apply(models)
        # Fetches 2..5 each supersede the other chunk's pricing context; fetch 6 is the final allowed pass and settles.
        if models and 2 <= fetches.call_count <= 1 + aggregator._MAX_PRICING_PASSES:
            _bump_catalog()

    monkeypatch.setattr(aggregator, "apply_used_model_rates", apply)

    result = aggregator._read_priced_sessions_incremental(two_store_sources)

    assert result is not None
    assert {session["id"] for session in result} == {"codex-1", "claude-1"}
    assert fetches.call_count == 2 + aggregator._MAX_PRICING_PASSES


def test_incremental_read_learns_models_up_front_across_sources(monkeypatch, two_store_sources):
    fetches = Mock(wraps=aggregator._fetch_stale_sessions)
    monkeypatch.setattr(aggregator, "_fetch_stale_sessions", fetches)
    real_apply = aggregator.apply_used_model_rates
    discovered: set[str] = set()

    def apply(models):
        real_apply(models)
        new = {model for _provider, model in models} - discovered
        if new:
            discovered.update(new)
            _bump_catalog()  # a newly discovered model changes the catalog

    monkeypatch.setattr(aggregator, "apply_used_model_rates", apply)

    result = aggregator._read_priced_sessions_incremental(two_store_sources)

    assert result is not None
    assert len(result) == 2
    assert fetches.call_count == 2  # one fetch per stale session, no repricing pass
