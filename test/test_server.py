#!/usr/bin/env python3
"""Automated endpoint tests for the AI Tools Usage & Cost Visualizer."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
import uvicorn

import src.app as app_module
from src.app import NO_STORE_HEADERS, _static_asset_version, version_static_assets
from src.parsers import aggregator
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient, _make_session
from tests_agy_support import write_conversation

# Pinned byte for byte: the estimated-token copy shown for AGY sessions with no
# recorded counts (index footnote and the `EST_TOOLTIP` string in utils.js).
EST_FOOTNOTE_HTML = (
    '<p class="footnote" id="models-est-footnote" hidden>'
    'Rows marked <span class="chip">est.</span> or ~ are Antigravity sessions with no '
    'recorded token counts. Their tokens are estimated from transcript text, with a flat '
    '45% treated as cached after the first call.</p>'
)
EST_TOOLTIP = (
    'Estimated from transcript text because Antigravity recorded no token counts for this '
    'session. Other counts are the exact figures each tool recorded.'
)


def test_version_static_assets_pins_mtime_and_replaces_stale_query() -> None:
    html = (
        '<script src="/static/js/charts.js"></script>'
        '<link rel="stylesheet" href="/static/css/dashboard.css?v=old">'
        '<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>'
    )
    charts_v = _static_asset_version("/static/js/charts.js")
    css_v = _static_asset_version("/static/css/dashboard.css")
    out = version_static_assets(html)
    assert f'/static/js/charts.js?v={charts_v}' in out
    assert f'/static/css/dashboard.css?v={css_v}' in out
    assert "v=old" not in out
    assert 'src="https://cdn.jsdelivr.net/npm/chart.js"' in out


def test_index_html_cache_busts_charts_js() -> None:
    html = (Path(__file__).resolve().parents[1] / "src" / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    out = version_static_assets(html)
    charts_v = _static_asset_version("/static/js/charts.js")
    assert "Cost by tool" in out
    assert 'id="split-mode"' in out
    assert 'id="drivers-content"' in out and "What moved spend" in out
    assert out.index('id="readout-tokens"') < out.index('id="haiku-basis"') < out.index('id="readout-haiku"') < out.index('id="readout-rate"')
    assert '<ul id="capture-status" class="capture-status" aria-label="Capture status" hidden>' in out
    assert '<div id="store-health-banner" class="store-health-banner" role="status" hidden>' in out
    assert '<main id="main" class="page">\n    <div id="store-health-banner"' in out
    assert out.index('id="store-health-banner"') < out.index('<section class="meter"')
    assert f"/static/js/charts.js?v={charts_v}" in out
    assert "Cost / 1K Tokens" not in out
    assert EST_FOOTNOTE_HTML in out
    utils_js = (Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "utils.js").read_text(
        encoding="utf-8"
    )
    assert f"const EST_TOOLTIP = '{EST_TOOLTIP}';" in utils_js


def test_no_store_headers_are_complete() -> None:
    assert "no-store" in NO_STORE_HEADERS["Cache-Control"]
    assert NO_STORE_HEADERS["Pragma"] == "no-cache"
    assert NO_STORE_HEADERS["Expires"] == "0"


def test_dashboard_lifespan_retries_t3_antigravity_sync(tmp_path, monkeypatch) -> None:
    t3_home = tmp_path / "t3"
    profile = t3_home / "userdata/providers/antigravity/account/antigravity-acp"
    write_conversation(profile, "t3-session", [{
        "uncached": 100, "cache_read": 20, "output": 10, "model": "gemini-3.8-flash",
    }])
    monkeypatch.setenv("T3CODE_HOME", str(t3_home))
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    original_sync = app_module.T3AntigravityCapture.sync

    async def start_and_wait_for_import() -> None:
        synced = asyncio.Event()
        loop = asyncio.get_running_loop()
        first_attempt = True

        def sync(capture):
            nonlocal first_attempt
            if first_attempt:
                first_attempt = False
                capture.next_sync_delay_seconds = 0.01
                raise sqlite3.OperationalError("database is locked")
            count = original_sync(capture)
            if count:
                loop.call_soon_threadsafe(synced.set)
            return count

        monkeypatch.setattr(app_module.T3AntigravityCapture, "sync", sync)
        async with app_module.app.router.lifespan_context(app_module.app):
            await asyncio.wait_for(synced.wait(), timeout=5)

    asyncio.run(start_and_wait_for_import())
    with TestClient(app_module.app) as client:
        response = client.get("/api/usage?tool=agy&time_range=all")
    assert response.status_code == 200
    (session,) = response.json()["sessions"]
    assert session["id"] == "t3-session"
    assert session["total_tokens"] == 130
    assert session["estimated"] is False


def test_prewarm_usage_caches_prioritizes_the_dashboard_default(monkeypatch) -> None:
    calls: list[tuple[str, str, bool, bool, bool, tuple[str, ...], bool]] = []

    def get_usage_response(
        tool: str, time_range: str, *, include_sessions: bool = True, include_window_bounds: bool = True,
        include_cost_breakdown: bool = False, defer: tuple[str, ...] = (), bill_only: bool = False,
    ) -> bytes:
        calls.append((
            tool, time_range, include_sessions, include_window_bounds, include_cost_breakdown, tuple(sorted(defer)), bill_only,
        ))
        return b"{}"

    monkeypatch.setattr(app_module, "_get_usage_response", get_usage_response)
    app_module._prewarm_usage_caches()

    assert calls == [("all", "month", False, False, True, ("comparison", "heatmap", "session_groups"), True)]


def _defer_usage_client(monkeypatch, calls: list[tuple[str, ...]]) -> TestClient:
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    real_key = app_module.usage_cache_key
    real_usage = app_module.get_tool_usage
    now = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)

    def fixed_minute(*args, **kwargs):
        key = real_key(*args, **kwargs)
        return key._replace(minute=1) if key is not None else None

    def get_tool_usage(tool, **kwargs):
        calls.append(tuple(sorted(kwargs.get("defer", ()))))
        return real_usage(tool, now=now, **kwargs)

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)
    monkeypatch.setattr(app_module, "get_tool_usage", get_tool_usage)
    session = _make_session(
        "codex", "defer-1", "One", "gpt-6-luna",
        input_tokens=1_000, cached_tokens=0, output_tokens=100, reported_cost=0.5,
    )
    timestamp = now - timedelta(days=1)
    session.created_at = session.start_time = session.end_time = session.activity_at = timestamp
    session.events[0].timestamp = timestamp
    write_usage_sessions("codex", [session])
    return TestClient(app_module.app)


def test_usage_without_defer_has_no_deferred_key(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    client = _defer_usage_client(monkeypatch, calls)

    response = client.get("/api/usage?tool=all&time_range=month")

    assert response.status_code == 200
    assert "deferred" not in response.json()
    assert calls == [()]


def test_today_filter_is_shared_by_usage_sessions_and_routing(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    fixed_now = datetime(2026, 6, 15, 8, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or fixed_now)
    local_midnight = fixed_now.replace(hour=0) - timedelta(hours=5, minutes=30)
    sessions = []
    for session_id, model, timestamp in (
        ("today", "gpt-6-luna", local_midnight),
        ("yesterday", "old-model", local_midnight - timedelta(seconds=1)),
    ):
        session = _make_session(
            "codex", session_id, session_id, model,
            input_tokens=1_000, cached_tokens=0, output_tokens=100,
        )
        session.created_at = session.start_time = session.end_time = session.activity_at = timestamp
        session.events[0].timestamp = timestamp
        sessions.append(session)
    write_usage_sessions("codex", sessions)
    client = TestClient(app_module.app)

    usage = client.get("/api/usage?tool=codex&time_range=today")
    page = client.get("/api/usage/sessions?tool=codex&time_range=today")
    routing = client.get("/api/routing-simulation?tool=codex&time_range=today")

    assert usage.status_code == page.status_code == routing.status_code == 200
    assert usage.json()["time_range"] == "today"
    assert usage.json()["summary"]["session_count"] == 1
    assert [session["id"] for session in page.json()["sessions"]] == ["today"]
    assert {model["key"] for model in routing.json()["source_models"]} == {"codex|gpt-6-luna"}


def test_usage_defer_tokens_are_normalised_and_forwarded(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    client = _defer_usage_client(monkeypatch, calls)

    response = client.get("/api/usage?tool=all&time_range=month&defer= heatmap , , heatmap , comparison ")

    assert response.status_code == 200
    assert response.json().get("deferred") == ["comparison", "heatmap"]
    assert calls == [("comparison", "heatmap")]


def test_staged_month_omits_session_groups_until_insights_requests_them(monkeypatch) -> None:
    group = Mock(wraps=aggregator._session_group_analytics)
    monkeypatch.setattr(aggregator, "_session_group_analytics", group)
    client = _defer_usage_client(monkeypatch, [])
    month = "/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false"
    legacy_url = f"{month}&defer=heatmap,comparison"
    group_fields = {"avg_cost_per_session_usd", "avg_tokens_per_session", "top_sessions"}

    bill = client.get(f"{legacy_url},session_groups")
    calendar = client.get(f"{month}&defer=comparison,session_groups")
    assert bill.status_code == calendar.status_code == 200
    assert bill.json()["deferred"] == ["comparison", "heatmap", "session_groups"]
    assert calendar.json()["deferred"] == ["comparison", "session_groups"]
    assert "heatmap_daily" in calendar.json()
    assert group_fields.isdisjoint(bill.json()["analytics"])
    assert group_fields.isdisjoint(calendar.json()["analytics"])
    group.assert_not_called()

    legacy = client.get(legacy_url, headers={"If-None-Match": bill.headers["etag"]})
    insights = client.get(month)
    assert legacy.status_code == insights.status_code == 200
    assert legacy.headers["etag"] != bill.headers["etag"]
    assert group.call_count == 2
    assert "deferred" not in insights.json()
    for field in group_fields:
        assert insights.json()["analytics"][field] == legacy.json()["analytics"][field]


def test_usage_rejects_unknown_defer_token(monkeypatch) -> None:
    client = _defer_usage_client(monkeypatch, [])

    response = client.get("/api/usage?tool=all&time_range=month&defer=comparison,bogus")

    assert response.status_code == 400


def test_usage_staging_off_ignores_defer(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_STAGED", "0")
    calls: list[tuple[str, ...]] = []
    client = _defer_usage_client(monkeypatch, calls)

    response = client.get("/api/usage?tool=all&time_range=month&defer=heatmap,comparison,session_groups,bogus")

    assert response.status_code == 200
    assert "deferred" not in response.json()
    assert "top_sessions" in response.json()["analytics"]
    assert calls == [()]


def test_usage_defer_representation_has_its_own_etag(monkeypatch) -> None:
    client = _defer_usage_client(monkeypatch, [])
    month = "/api/usage?tool=all&time_range=month"
    deferred_url = f"{month}&defer=heatmap,comparison"

    plain = client.get(month)
    deferred = client.get(deferred_url)

    assert plain.status_code == deferred.status_code == 200
    assert deferred.headers["etag"] != plain.headers["etag"]
    assert client.get(deferred_url, headers={"If-None-Match": deferred.headers["etag"]}).status_code == 304
    assert client.get(deferred_url, headers={"If-None-Match": plain.headers["etag"]}).status_code == 200


def test_month_bill_view_is_distinct_and_matches_summary(monkeypatch) -> None:
    client = _defer_usage_client(monkeypatch, [])
    bill_url = "/api/usage?tool=all&time_range=month&view=bill"
    summary_url = (
        "/api/usage?tool=all&time_range=month&view=summary&include_cost_breakdown=true"
        "&defer=heatmap,comparison,session_groups"
    )

    bill = client.get(bill_url)
    summary = client.get(summary_url)
    assert bill.status_code == summary.status_code == 200
    assert bill.json()["view"] == "bill"
    assert bill.json()["summary"] == summary.json()["summary"]
    assert bill.json()["analytics"]["monthly_projection_usd"] > 0
    for field in ("monthly_projection_usd", "projected_30d_usd", "projection_basis"):
        assert bill.json()["analytics"][field] == summary.json()["analytics"][field]
    assert "pricing" not in bill.json()
    assert bill.headers["etag"] != summary.headers["etag"]
    assert client.get(bill_url, headers={"If-None-Match": bill.headers["etag"]}).status_code == 304
    assert client.get(summary_url, headers={"If-None-Match": bill.headers["etag"]}).status_code == 200
    for query in ("tool=codex&time_range=month", "tool=all&time_range=7d", "tool=all&time_range=month&start=2026-01-01"):
        assert client.get(f"/api/usage?{query}&view=bill").status_code == 400


def test_bill_view_with_staging_disabled_returns_complete_summary(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_STAGED", "0")
    client = _defer_usage_client(monkeypatch, [])
    response = client.get("/api/usage?tool=all&time_range=month&view=bill")
    assert response.status_code == 200
    assert "pricing" in response.json()
    assert "cost_split_usd" in response.json()["summary"]
    assert "top_sessions" in response.json()["analytics"]
    assert "deferred" not in response.json()


def test_dashboard_lifespan_prewarms_usage_caches(monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: calls.append(("refresh_pricing",)))
    write_usage_sessions("codex", [_make_session(
        "codex", "prewarm", "Prewarm", "gpt-6-luna",
        input_tokens=10, cached_tokens=0, output_tokens=1,
    )])
    real_usage = app_module.get_tool_usage
    real_key = app_module.usage_cache_key
    real_prewarm = app_module._prewarm_usage_caches

    def fixed_minute(*args, **kwargs):
        return real_key(*args, **kwargs)._replace(minute=1)

    def get_tool_usage(tool, **kwargs):
        calls.append(("get_tool_usage", tool, kwargs))
        return real_usage(tool, **kwargs)

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)
    monkeypatch.setattr(app_module, "get_tool_usage", get_tool_usage)

    async def run_lifespan() -> None:
        loop = asyncio.get_running_loop()
        warmed = asyncio.Event()

        def prewarm() -> None:
            real_prewarm()
            loop.call_soon_threadsafe(warmed.set)

        monkeypatch.setattr(app_module, "_prewarm_usage_caches", prewarm)
        async with app_module.app.router.lifespan_context(app_module.app):
            await asyncio.wait_for(warmed.wait(), timeout=5)

    asyncio.run(run_lifespan())
    with TestClient(app_module.app) as client:
        first = client.get("/api/usage?tool=all&time_range=month&view=bill")
        assert first.status_code == 200
        assert first.json()["view"] == "bill"
        assert [call[2]["time_range"] for call in calls if call[0] == "get_tool_usage"] == ["month"]
        dashboard_response = client.get(
            "/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false"
            "&include_cost_breakdown=true&defer=heatmap,comparison,session_groups"
        )
        assert [call[2]["time_range"] for call in calls if call[0] == "get_tool_usage"] == ["month", "month"]
        response = client.get("/api/usage?view=summary&include_window_bounds=false")
        all_time_response = client.get("/api/usage?time_range=all&view=summary")
    assert dashboard_response.status_code == 200
    dashboard_usage = dashboard_response.json()
    assert dashboard_usage["time_range"] == "month"
    assert dashboard_usage["tool_costs"][0]["tool"] == "codex"
    assert response.status_code == 200
    usage = response.json()
    assert usage["time_range"] == "30d"
    assert usage["tool_costs"][0]["tool"] == "codex"
    assert "cost_split_usd" not in usage["summary"]
    assert "cost_split_usd" in dashboard_usage["summary"]
    assert all_time_response.status_code == 200
    all_time_usage = all_time_response.json()
    assert all_time_usage["time_range"] == "all"
    assert all_time_usage["summary"]["session_count"] == 1
    assert [call[2]["time_range"] for call in calls if call[0] == "get_tool_usage"] == ["month", "month", "30d", "all"]


def test_dashboard_lifespan_skips_usage_prewarm_when_disabled(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_PREWARM", "0")
    prewarm_started: list[str] = []

    async def record_prewarm() -> None:
        prewarm_started.append("prewarm")

    monkeypatch.setattr(app_module, "_prewarm_usage", record_prewarm)

    async def run_lifespan() -> None:
        async with app_module.app.router.lifespan_context(app_module.app):
            # One loop turn lets a task created by the lifespan run its first step.
            await asyncio.sleep(0)

    asyncio.run(run_lifespan())
    assert prewarm_started == []


TEST_HOST = "127.0.0.1"
TEST_PORT = 8799
BASE_URL = f"http://{TEST_HOST}:{TEST_PORT}"


def run_server() -> None:
    config = uvicorn.Config(
        "src.app:app",
        host=TEST_HOST,
        port=TEST_PORT,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server.run()


def fetch_url(path: str) -> tuple[int, dict | str]:
    status, body, _headers = fetch_url_with_headers(path)
    return status, body


def fetch_url_with_headers(path: str) -> tuple[int, dict | str, dict[str, str]]:
    url = f"{BASE_URL}{path}"
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            headers = {str(key).lower(): str(value) for key, value in resp.headers.items()}
            content_type = headers.get("content-type", "")
            raw = resp.read().decode("utf-8")
            if "application/json" in content_type:
                return resp.status, json.loads(raw), headers
            return resp.status, raw, headers
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        headers = {str(key).lower(): str(value) for key, value in e.headers.items()} if e.headers else {}
        try:
            return e.code, json.loads(raw), headers
        except Exception:
            return e.code, raw, headers


def main() -> None:
    print("\n--- Starting background test server ---")
    server_thread = threading.Thread(target=run_server, daemon=True)
    server_thread.start()

    # Wait for server to bind
    for _ in range(30):
        time.sleep(0.2)
        try:
            with urllib.request.urlopen(f"{BASE_URL}/api/health", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            pass
    else:
        raise RuntimeError("Server failed to start within timeout.")

    print(f"✓ Test server active on {BASE_URL}")

    # 1. Test /api/health
    status, data = fetch_url("/api/health")
    assert status == 200, f"Expected 200, got {status}"
    assert data["status"] == "ok", f"Expected ok status, got {data}"
    assert "timestamp" in data, "Missing timestamp in health response"
    print("✓ GET /api/health passed")

    # 2. Test / (Dashboard HTML)
    status, html, headers = fetch_url_with_headers("/")
    assert status == 200, f"Expected 200, got {status}"
    assert "<!DOCTYPE html>" in html
    assert "AI Usage & Cost Visualizer" in html
    assert "Usage meter" in html
    assert "API calls" in html
    assert "odo-total-cost" in html
    assert "model-ledger" in html
    assert "daily-usage-heatmap" in html
    assert "Last 30 days" in html
    assert "models-table-body" in html
    assert "time-range-select" in html
    assert "export-sessions-btn" not in html
    assert "unpriced-summary-banner" in html
    assert "Projected 30-day cost" in html
    assert "Projected Monthly Cost" not in html
    assert "/static/js/charts.js?v=" in html
    assert EST_FOOTNOTE_HTML in html
    assert "no-store" in headers.get("cache-control", "")
    print("✓ GET / (Dashboard HTML) passed")

    # 3. Test Static Assets
    for asset in ["/static/css/dashboard.css", "/static/js/odometer.js", "/static/js/dashboard.js"]:
        st, content, headers = fetch_url_with_headers(asset)
        assert st == 200, f"Failed to fetch {asset}: {st}"
        assert len(content) > 100
        assert "no-store" in headers.get("cache-control", "")
        print(f"✓ GET {asset} passed ({len(content)} bytes)")

    # 4. Test /api/pricing
    status, pricing, headers = fetch_url_with_headers("/api/pricing")
    assert status == 200, f"Expected 200, got {status}"
    assert "gpt-6-astra" in pricing
    assert "Gemini 3.8 Flash (High)" in pricing
    assert "Claude Sonnet 5.5" in pricing
    assert "Claude Opus 5.5" in pricing
    assert pricing["Claude Sonnet 5.5"]["uncached_input"] == 2.0
    assert pricing["Claude Opus 5.5"]["uncached_input"] == 4.0
    assert pricing["gpt-6-astra"]["uncached_input"] == 10.0
    assert "no-store" in headers.get("cache-control", "")
    print(f"✓ GET /api/pricing passed ({len(pricing)} models)")

    # 5. Test all-time usage across all tools
    status, usage_all, headers = fetch_url_with_headers("/api/usage?tool=all&time_range=all")
    assert status == 200, f"Expected 200, got {status}"
    assert usage_all["tool"] == "all"
    assert "no-store" in headers.get("cache-control", "")
    assert "summary" in usage_all and "models" in usage_all and "timeline" in usage_all and "sessions" in usage_all
    assert set(usage_all["store"]) == {"path", "database_exists", "readable", "error", "providers"}
    assert "hourly_timeline" in usage_all and "weekday_hour" in usage_all
    assert "heatmap_daily" in usage_all
    assert len(usage_all["hourly_timeline"]) == 24
    assert len(usage_all["weekday_hour"]) == 168
    assert len(usage_all["heatmap_daily"]) == 30
    assert "analytics" in usage_all
    assert {
        "top_sessions",
        "daily_calls",
        "projected_30d_usd",
        "monthly_projection_usd",
        "comparison",
    }.issubset(usage_all["analytics"])
    assert usage_all["analytics"]["projected_30d_usd"] == usage_all["analytics"]["monthly_projection_usd"]
    assert all("usage_events" not in session for session in usage_all["sessions"] if isinstance(session, dict))
    s = usage_all["summary"]
    assert s["total_tokens"] > 0
    assert s["cost_cached_usd"] > 0
    print(f"✓ All-time usage passed (Total tokens: {s['total_tokens']:,}, Cost: ${s['cost_cached_usd']:.4f})")

    # 6. Test /api/usage?tool=codex
    status, usage_codex = fetch_url("/api/usage?tool=codex")
    assert status == 200, f"Expected 200, got {status}"
    assert usage_codex["tool"] == "codex"
    print(f"✓ GET /api/usage?tool=codex passed (Codex tokens: {usage_codex['summary']['total_tokens']:,})")

    # 7. Test time-range filtering
    status, usage_7d = fetch_url("/api/usage?tool=all&time_range=7d")
    assert status == 200, f"Expected 200, got {status}"
    assert usage_7d["time_range"] == "7d"
    assert usage_7d["summary"]["session_count"] <= usage_all["summary"]["session_count"]
    assert usage_7d["analytics"]["comparison"]["label"] == "previous 7 days"
    print(f"✓ GET /api/usage?time_range=7d passed (Sessions: {usage_7d['summary']['session_count']})")

    # 8. Test /api/usage?tool=agy
    status, usage_agy = fetch_url("/api/usage?tool=agy")
    assert status == 200, f"Expected 200, got {status}"
    assert usage_agy["tool"] == "antigravity"
    print(f"✓ GET /api/usage?tool=agy passed (AGY tokens: {usage_agy['summary']['total_tokens']:,})")

    # 8b. Test /api/usage?tool=claude-code and tool=claude
    status, usage_claude = fetch_url("/api/usage?tool=claude-code")
    assert status == 200, f"Expected 200, got {status}"
    assert usage_claude["tool"] == "claude-code"
    status_alias, usage_cc_alias = fetch_url("/api/usage?tool=claude")
    assert status_alias == 200, f"Expected 200, got {status_alias}"
    assert usage_cc_alias["tool"] == "claude-code"
    print(f"✓ GET /api/usage?tool=claude-code passed (Claude tokens: {usage_claude['summary']['total_tokens']:,})")

    # 9. Test invalid tool
    status, err = fetch_url("/api/usage?tool=invalid_tool")
    assert status == 400, f"Expected 400, got {status}: {err}"
    print("✓ GET /api/usage with invalid tool properly rejected with HTTP 400")

    # 10. Test invalid time range
    status, err = fetch_url("/api/usage?time_range=invalid_range")
    assert status == 400, f"Expected 400, got {status}: {err}"
    print("✓ GET /api/usage with invalid time range properly rejected with HTTP 400")

    print("\n========================================")
    print("  ALL API & DASHBOARD TESTS PASSED!     ")
    print("========================================\n")


if __name__ == "__main__":
    main()
