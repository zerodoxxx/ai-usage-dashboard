"""Parity tests comparing Antigravity SQLite costs/views against the dashboard."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import src.app as app_module
import src.pricing as pricing_module
from scripts import agy_usage_writer as writer
from src import t3_agy_usage as t3_capture
from src.litellm_pricing import build_index
from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient
from tests_agy_support import write_conversation

START = 1_790_000_000


@pytest.fixture(autouse=True)
def isolate_pricing_and_dashboard_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate pricing globals, forbid network access, and clear dashboard caches."""
    def forbidden_urlopen(*_args: Any, **_kwargs: Any):
        raise AssertionError("Network access is forbidden in AGY SQL parity tests")

    monkeypatch.setattr(pricing_module, "urlopen", forbidden_urlopen)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setenv("AI_USAGE_PRICING_CACHE", str(tmp_path / "litellm-pricing.json"))

    orig_entries = dict(pricing_module.PRICING_CATALOG._entries)
    orig_model_pricing = dict(pricing_module.MODEL_PRICING)
    orig_pricing_states = {k: dict(v) for k, v in pricing_module._PRICING_STATES.items()}
    orig_index_by_key = {k: dict(v) for k, v in pricing_module._PRICING_INDEX_BY_KEY.items()}
    orig_active_key = pricing_module._ACTIVE_PRICING_CACHE_KEY
    orig_used_models = set(pricing_module._USED_MODELS)
    orig_applied_pairs_version = dict(pricing_module._APPLIED_PAIRS_VERSION)
    orig_version = pricing_module._PRICING_INDEX_VERSION
    orig_worker = pricing_module._PRICING_REFRESH_THREAD

    with app_module._USAGE_RESPONSE_CACHE_LOCK:
        app_module._USAGE_RESPONSE_CACHE.clear()
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()

    yield

    worker = pricing_module._PRICING_REFRESH_THREAD
    if worker is not None and worker is not orig_worker:
        worker.join(timeout=5)
        assert not worker.is_alive()
    pricing_module._PRICING_REFRESH_THREAD = orig_worker
    pricing_module.PRICING_CATALOG._entries = orig_entries
    pricing_module.MODEL_PRICING.clear()
    pricing_module.MODEL_PRICING.update(orig_model_pricing)
    pricing_module._PRICING_STATES.clear()
    pricing_module._PRICING_STATES.update(orig_pricing_states)
    pricing_module._PRICING_INDEX_BY_KEY.clear()
    pricing_module._PRICING_INDEX_BY_KEY.update(orig_index_by_key)
    pricing_module._ACTIVE_PRICING_CACHE_KEY = orig_active_key
    pricing_module._USED_MODELS.clear()
    pricing_module._USED_MODELS.update(orig_used_models)
    pricing_module._APPLIED_PAIRS_VERSION.clear()
    pricing_module._APPLIED_PAIRS_VERSION.update(orig_applied_pairs_version)
    pricing_module._PRICING_INDEX_VERSION = orig_version

    with app_module._USAGE_RESPONSE_CACHE_LOCK:
        app_module._USAGE_RESPONSE_CACHE.clear()
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()


def _vertex_entry(uncached: float, cached: float, output: float) -> dict[str, Any]:
    return {
        "litellm_provider": "vertex_ai-language-models",
        "mode": "chat",
        "input_cost_per_token": uncached / 1e6,
        "output_cost_per_token": output / 1e6,
        "cache_read_input_token_cost": cached / 1e6,
    }


def _make_local_feed() -> dict[str, Any]:
    """Feed containing index-only AGY models, overridden rates, and validation peers."""
    feed: dict[str, Any] = {
        "gemini-3.7-flash": _vertex_entry(1.1, 0.11, 5.5),
        "gemini-3.6-flash": _vertex_entry(0.9, 0.09, 4.5),
        "gemini-3.1-pro-preview": _vertex_entry(2.1, 0.21, 13.0),
        # Override static Gemini 3.8 Flash rate (bundled 0.75/0.075/3.75) to prove local index wins.
        "gemini-3.8-flash": _vertex_entry(1.5, 0.15, 7.5),
        "claude-sonnet-5-5": {
            "litellm_provider": "anthropic",
            "mode": "chat",
            "input_cost_per_token": 2.2e-6,
            "output_cost_per_token": 11.0e-6,
            "cache_read_input_token_cost": 2.2e-7,
            "cache_creation_input_token_cost": 2.75e-6,
        },
        "deepseek-v4-pro": {
            "litellm_provider": "deepseek",
            "mode": "chat",
            "input_cost_per_token": 1.32e-6,
            "output_cost_per_token": 3.96e-6,
            "cache_read_input_token_cost": 4.4e-8,
        },
    }
    for index in range(1, 20):
        feed[f"dummy-openai-{index}"] = {
            "litellm_provider": "openai",
            "mode": "chat",
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 2e-6,
        }
    return feed


def _write_local_catalog(cache_path: Path | None = None, *, stale: bool = False) -> Path:
    target = cache_path or pricing_module.pricing_cache_path()
    fetched = datetime.now(timezone.utc) - (timedelta(days=5) if stale else timedelta(minutes=5))
    pricing_module._write_pricing_cache(target, build_index(_make_local_feed()), fetched.isoformat())
    return target


def _dashboard_usage() -> dict[str, Any]:
    with TestClient(app_module.app) as client:
        response = client.get("/api/usage?tool=agy&time_range=all")
    assert response.status_code == 200
    return response.json()


def _query_sql(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


@pytest.mark.parametrize("capture_mode", ["hook", "backfill", "t3_sync"])
def test_index_only_and_aliased_model_sql_matches_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_mode: str,
) -> None:
    _write_local_catalog()
    db_path = tmp_path / "usage.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))

    calls = [
        {"uncached": 100_000, "cache_read": 200_000, "output": 50_000, "model": "gemini-3.7-flash"},
        {"uncached": 80_000, "cache_read": 120_000, "output": 20_000, "model": "gemini-3.7-flash-tiered"},
        {"uncached": 40_000, "cache_read": 60_000, "output": 10_000, "model": "gemini-3.8-flash"},
    ]

    if capture_mode == "t3_sync":
        state_dir = tmp_path / "userdata"
        agy_root = state_dir / "providers" / "antigravity" / "acct-1" / "antigravity-acp"
        for idx, call in enumerate(calls):
            write_conversation(agy_root, f"conv-index-{idx}", [call], start=START + idx * 300)
        assert t3_capture.T3AntigravityCapture(state_dir, db_path).sync() == 3
    else:
        agy_dir = tmp_path / "agy"
        for idx, call in enumerate(calls):
            write_conversation(agy_dir, f"conv-index-{idx}", [call], start=START + idx * 300)
        if capture_mode == "hook":
            for idx in range(len(calls)):
                assert writer.process_hook_payload(
                    {"conversationId": f"conv-index-{idx}"},
                    db_path=db_path,
                    agy_dir=agy_dir,
                ) is not None
        else:
            assert writer.backfill_agy_usage(db_path=db_path, agy_dir=agy_dir) == (3, 3)

    dash = _dashboard_usage()
    summary = dash["summary"]

    # Expected costs from local LiteLLM catalog:
    # gemini-3.7-flash: 100k*1.1/1M + 200k*0.11/1M + 50k*5.5/1M = 0.11 + 0.022 + 0.275 = 0.407
    # gemini-3.7-flash-tiered (aliased -> gemini-3.7-flash): 80k*1.1 + 120k*0.11 + 20k*5.5 = 0.088 + 0.0132 + 0.11 = 0.2112
    # gemini-3.8-flash (overridden local rate 1.5/0.15/7.5): 40k*1.5 + 60k*0.15 + 10k*7.5 = 0.06 + 0.009 + 0.075 = 0.144
    expected_total = pytest.approx(0.407 + 0.2112 + 0.144, abs=1e-6)
    assert summary["cost_cached_usd"] == expected_total
    assert summary["unpriced_model_count"] == 0

    (session_agg,) = _query_sql(
        db_path,
        "SELECT COUNT(*) AS n, SUM(cost_usd) AS cost_usd, "
        "SUM(cost_uncached_usd) AS cost_uncached_usd, SUM(savings_usd) AS savings_usd "
        "FROM sessions WHERE provider = 'antigravity'",
    )
    assert session_agg["n"] == 3
    assert session_agg["cost_usd"] == pytest.approx(summary["cost_cached_usd"], abs=1e-6)
    assert session_agg["cost_uncached_usd"] == pytest.approx(summary["cost_uncached_usd"], abs=1e-6)
    assert session_agg["savings_usd"] == pytest.approx(summary["savings_usd"], abs=1e-6)

    event_rows = _query_sql(
        db_path,
        "SELECT model, cost_usd, cost_source FROM token_events WHERE provider = 'antigravity' ORDER BY model",
    )
    assert [row["cost_source"] for row in event_rows] == ["estimated", "estimated", "estimated"]
    assert sum(row["cost_usd"] for row in event_rows) == pytest.approx(summary["cost_cached_usd"], abs=1e-6)

    (daily_view,) = _query_sql(db_path, "SELECT cost_usd FROM provider_daily_summary WHERE provider = 'antigravity'")
    (legacy_daily,) = _query_sql(db_path, "SELECT cost_usd FROM daily_summary")
    assert daily_view["cost_usd"] == round(summary["cost_cached_usd"], 4)
    assert legacy_daily["cost_usd"] == daily_view["cost_usd"]

    model_view = {
        row["model"]: row["cost_usd"]
        for row in _query_sql(db_path, "SELECT model, cost_usd FROM provider_model_summary WHERE provider = 'antigravity'")
    }
    legacy_model = {
        row["model"]: row["cost_usd"]
        for row in _query_sql(db_path, "SELECT model, cost_usd FROM model_summary")
    }
    assert model_view == legacy_model
    assert sum(model_view.values()) == pytest.approx(round(summary["cost_cached_usd"], 4), abs=1e-4)

    dash_models = {row["canonical_model"]: row for row in dash["models"]}
    assert dash_models["gemini-3.7-flash"]["pricing_status"] == "known"
    assert dash_models["gemini-3.7-flash-tiered"]["pricing_status"] == "known"
    assert model_view["gemini-3.7-flash"] == round(dash_models["gemini-3.7-flash"]["est_cost_cached_usd"], 4)
    assert model_view["gemini-3.7-flash-tiered"] == round(dash_models["gemini-3.7-flash-tiered"]["est_cost_cached_usd"], 4)


@pytest.mark.parametrize("capture_mode", ["hook", "backfill"])
def test_mixed_rates_and_unpriced_sql_matches_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_mode: str,
) -> None:
    _write_local_catalog()
    db_path = tmp_path / "usage.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    agy_dir = tmp_path / "agy"

    # Mixed session: 3 priced calls (index-only, aliased, inferred claude) + 1 unpriced call.
    write_conversation(agy_dir, "conv-mixed", [
        {"uncached": 50_000, "cache_read": 100_000, "output": 20_000, "model": "gemini-3.7-flash"},
        {"uncached": 10_000, "cache_read": 20_000, "output": 5_000, "model": "gemini-3.1-pro-low"},
        {"uncached": 20_000, "cache_read": 0, "output": 5_000, "model": "claude-sonnet-5-5"},
        {"uncached": 5_000, "cache_read": 1_000, "output": 2_000, "model": "totally-unknown-model"},
    ], start=START)
    # Purely unpriced session using unlisted routing id.
    write_conversation(agy_dir, "conv-unpriced", [
        {"uncached": 30_000, "cache_read": 10_000, "output": 4_000, "model": "gemini-default"},
    ], start=START + 600)

    if capture_mode == "hook":
        assert writer.process_hook_payload({"conversationId": "conv-mixed"}, db_path=db_path, agy_dir=agy_dir) is not None
        assert writer.process_hook_payload({"conversationId": "conv-unpriced"}, db_path=db_path, agy_dir=agy_dir) is not None
    else:
        assert writer.backfill_agy_usage(db_path=db_path, agy_dir=agy_dir) == (2, 5)

    dash = _dashboard_usage()
    summary = dash["summary"]

    # Expected:
    # gemini-3.7-flash: 0.055 + 0.011 + 0.11 = 0.176
    # gemini-3.1-pro-low (alias -> gemini-3.1-pro-preview 2.1/0.21/13.0): 0.021 + 0.0042 + 0.065 = 0.0902
    # claude-sonnet-5-5 (2.2/0.22/11.0): 0.044 + 0.055 = 0.099
    # totally-unknown-model & gemini-default: 0.0
    assert summary["cost_cached_usd"] == pytest.approx(0.176 + 0.0902 + 0.099, abs=1e-6)
    assert summary["unpriced_models"] == ["gemini-default", "totally-unknown-model"]

    sessions_by_id = {
        row["session_id"]: row
        for row in _query_sql(db_path, "SELECT session_id, model, cost_usd, cost_source FROM sessions WHERE provider = 'antigravity'")
    }
    assert sessions_by_id["conv-mixed"]["model"] == "mixed"
    assert sessions_by_id["conv-mixed"]["cost_source"] == "estimated"
    assert sessions_by_id["conv-mixed"]["cost_usd"] == pytest.approx(summary["cost_cached_usd"], abs=1e-6)
    assert sessions_by_id["conv-unpriced"]["model"] == "gemini-default"
    assert sessions_by_id["conv-unpriced"]["cost_source"] == "unpriced"
    assert sessions_by_id["conv-unpriced"]["cost_usd"] == 0.0

    events_by_model = {
        row["model"]: row
        for row in _query_sql(db_path, "SELECT model, cost_usd, cost_source FROM token_events WHERE provider = 'antigravity'")
    }
    assert events_by_model["gemini-3.7-flash"]["cost_source"] == "estimated"
    assert events_by_model["gemini-3.7-flash"]["cost_usd"] == pytest.approx(0.176, abs=1e-6)
    assert events_by_model["gemini-3.1-pro-low"]["cost_source"] == "estimated"
    assert events_by_model["gemini-3.1-pro-low"]["cost_usd"] == pytest.approx(0.0902, abs=1e-6)
    assert events_by_model["claude-sonnet-5-5"]["cost_source"] == "estimated"
    assert events_by_model["claude-sonnet-5-5"]["cost_usd"] == pytest.approx(0.099, abs=1e-6)
    assert events_by_model["totally-unknown-model"]["cost_source"] == "unpriced"
    assert events_by_model["totally-unknown-model"]["cost_usd"] == 0.0
    assert events_by_model["gemini-default"]["cost_source"] == "unpriced"
    assert events_by_model["gemini-default"]["cost_usd"] == 0.0

    (daily_view,) = _query_sql(db_path, "SELECT cost_usd FROM provider_daily_summary WHERE provider = 'antigravity'")
    assert daily_view["cost_usd"] == round(summary["cost_cached_usd"], 4)

    model_view = {
        row["model"]: row["cost_usd"]
        for row in _query_sql(db_path, "SELECT model, cost_usd FROM provider_model_summary WHERE provider = 'antigravity'")
    }
    assert model_view["gemini-default"] == 0.0
    assert sum(model_view.values()) == pytest.approx(round(summary["cost_cached_usd"], 4), abs=1e-4)


def test_tier2_and_tier3_capture_align_with_dashboard_using_local_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_local_catalog()
    monkeypatch.setattr(writer, "_ENC", None)
    monkeypatch.setattr(writer, "_ENCODING_ATTEMPTED", True)
    db_path = tmp_path / "usage.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))

    # Tier 2 root with index-only model in settings.json
    tier2_root = tmp_path / "gemini" / "antigravity"
    tier2_root.mkdir(parents=True)
    (tier2_root / "settings.json").write_text(json.dumps({"model": "gemini-3.7-flash"}))
    t2_transcript = tier2_root / "brain" / "sess-t2" / "transcript.jsonl"
    t2_transcript.parent.mkdir(parents=True)
    t2_transcript.write_text("\n".join(map(json.dumps, [
        {"created_at": "2026-10-02T09:59:00Z", "source": "USER_EXPLICIT", "content": "hi"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 1,
            "content": "reply",
            "created_at": "2026-10-02T10:00:00Z",
            "input_tokens": 100_000,
            "cache_read_tokens": 50_000,
            "output_tokens": 10_000,
        },
    ])) + "\n")

    # Tier 3 root with Claude model in settings.json (verifies provider inference in parse_transcript too)
    tier3_root = tmp_path / "gemini" / "antigravity-cli"
    tier3_root.mkdir(parents=True)
    (tier3_root / "settings.json").write_text(json.dumps({"model": "claude-sonnet-5-5"}))
    t3_transcript = tier3_root / "brain" / "sess-t3" / "transcript.jsonl"
    t3_transcript.parent.mkdir(parents=True)
    t3_transcript.write_text("\n".join(map(json.dumps, [
        {"created_at": "2026-10-02T11:00:00Z", "source": "USER_EXPLICIT", "content": "one two"},
        {"created_at": "2026-10-02T11:01:00Z", "type": "PLANNER_RESPONSE", "content": "yes!"},
        {"created_at": "2026-10-02T11:02:00Z", "type": "PLANNER_RESPONSE", "content": "again"},
    ])) + "\n")

    assert writer.backfill_agy_usage(db_path=db_path, gemini_home=tmp_path / "gemini") == (2, 3)
    dash = _dashboard_usage()
    summary = dash["summary"]

    (session_agg,) = _query_sql(
        db_path,
        "SELECT SUM(cost_usd) AS cost_usd FROM sessions WHERE provider = 'antigravity'",
    )
    (daily_view,) = _query_sql(db_path, "SELECT cost_usd FROM provider_daily_summary WHERE provider = 'antigravity'")
    assert session_agg["cost_usd"] == pytest.approx(summary["cost_cached_usd"], abs=1e-6)
    assert daily_view["cost_usd"] == round(summary["cost_cached_usd"], 4)
    assert summary["unpriced_model_count"] == 0


def test_capture_uses_stale_local_cache_without_network_or_refresh_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_path = _write_local_catalog(stale=True)

    def forbidden_thread(*_args: Any, **_kwargs: Any):
        raise AssertionError("Capture must never spawn a background refresh thread")

    monkeypatch.setattr(pricing_module, "Thread", forbidden_thread)

    agy_dir = tmp_path / "agy"
    write_conversation(agy_dir, "conv-stale", [
        {"uncached": 100_000, "cache_read": 0, "output": 10_000, "model": "gemini-3.7-flash"},
    ], start=START)

    # Subprocess CLI hook capture in a fresh Python interpreter with no network.
    db_path = tmp_path / "cli-stale.db"
    env = os.environ.copy()
    env["AI_USAGE_PRICING_CACHE"] = str(cache_path)
    result = subprocess.run(
        [sys.executable, str(Path(writer.__file__)), "--agy-dir", str(agy_dir), "--db", str(db_path)],
        input=json.dumps({"conversationId": "conv-stale"}),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    (row,) = _query_sql(db_path, "SELECT cost_usd, cost_source FROM sessions WHERE session_id = 'conv-stale'")
    assert row["cost_source"] == "estimated"
    # 100k*1.1/1M + 10k*5.5/1M = 0.11 + 0.055 = 0.165
    assert row["cost_usd"] == pytest.approx(0.165, abs=1e-6)


def test_offline_without_cache_and_no_retroactive_edits_of_existing_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "usage.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    agy_dir = tmp_path / "agy"

    # 1. Offline without cache: index-only model stays explicitly unpriced (never falls back to Luna/Flash).
    write_conversation(agy_dir, "old-unpriced", [
        {"uncached": 100_000, "cache_read": 0, "output": 10_000, "model": "gemini-3.7-flash"},
    ], start=START)
    assert writer.process_hook_payload({"conversationId": "old-unpriced"}, db_path=db_path, agy_dir=agy_dir) == 110_000

    (old_row,) = _query_sql(db_path, "SELECT cost_usd, cost_source FROM sessions WHERE session_id = 'old-unpriced'")
    assert old_row["cost_usd"] == 0.0
    assert old_row["cost_source"] == "unpriced"

    # Also seed a session with a provider-reported cost that must be preserved.
    reported_session = UsageSession(
        id="reported-session",
        tool="antigravity",
        provider="antigravity",
        model="gemini-3.7-flash",
        created_at=datetime.fromtimestamp(START, tz=timezone.utc),
        start_time=datetime.fromtimestamp(START, tz=timezone.utc),
        end_time=datetime.fromtimestamp(START + 60, tz=timezone.utc),
        activity_at=datetime.fromtimestamp(START + 60, tz=timezone.utc),
        usage=TokenUsage(input_tokens=1000, output_tokens=500, total_tokens=1500),
        events=[
            UsageEvent(
                timestamp=datetime.fromtimestamp(START, tz=timezone.utc),
                model="gemini-3.7-flash",
                usage=TokenUsage(input_tokens=1000, output_tokens=500, total_tokens=1500),
                cost=CostEstimate(cached_usd=1.25, uncached_usd=1.50, savings_usd=0.25, reported_usd=1.25, source="reported"),
                event_id="reported-session:call:1",
            ),
        ],
        cost=CostEstimate(cached_usd=1.25, uncached_usd=1.50, savings_usd=0.25, reported_usd=1.25, source="reported"),
        call_count=1,
        metadata={"estimated": False, "token_source": "reported", "token_origin": "agy-conversation-db"},
    )
    assert write_usage_sessions("antigravity", [reported_session], db_path=db_path) == 1

    # 2. Local cache appears later; capturing a new session prices it without touching existing live rows.
    _write_local_catalog()
    write_conversation(agy_dir, "new-priced", [
        {"uncached": 100_000, "cache_read": 0, "output": 10_000, "model": "gemini-3.7-flash"},
    ], start=START + 120)
    assert writer.process_hook_payload({"conversationId": "new-priced"}, db_path=db_path, agy_dir=agy_dir) == 110_000

    rows = {
        row["session_id"]: row
        for row in _query_sql(db_path, "SELECT session_id, cost_usd, reported_cost_usd, cost_source FROM sessions")
    }
    assert rows["old-unpriced"]["cost_usd"] == 0.0
    assert rows["old-unpriced"]["cost_source"] == "unpriced"
    assert rows["reported-session"]["cost_usd"] == 1.25
    assert rows["reported-session"]["reported_cost_usd"] == 1.25
    assert rows["reported-session"]["cost_source"] == "reported"
    assert rows["new-priced"]["cost_usd"] == pytest.approx(0.165, abs=1e-6)
    assert rows["new-priced"]["cost_source"] == "estimated"
