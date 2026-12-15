"""HTTP boundary tests for GET /api/routing-simulation."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest

import src.app as app_module
from src.parsers import aggregator, session_lineage
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.pricing import MODEL_PRICING, PRICING_CATALOG
from src.usage_store import resolve_db_path, write_usage_sessions
from test_store_read_path import TestClient, _make_session


@pytest.fixture(autouse=True)
def isolate_routing_api_state(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    real_key = app_module.usage_cache_key

    def fixed_minute(*args, **kwargs):
        key = real_key(*args, **kwargs)
        return key._replace(minute=1) if key is not None else None

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)
    app_module._USAGE_RESPONSE_CACHE.clear()
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    aggregator._STORE_STATUS_CACHE.clear()
    session_lineage._PARENTS_CACHE = None
    yield
    app_module._USAGE_RESPONSE_CACHE.clear()
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    aggregator._STORE_STATUS_CACHE.clear()
    session_lineage._PARENTS_CACHE = None


def _session_with_events(
    tool: str,
    session_id: str,
    title: str,
    model: str,
    events: list[tuple[str, int, int, int, datetime]],
    *,
    reported_cost: float | None = None,
) -> UsageSession:
    event_objs = []
    uncached = cached = output = total = 0
    for idx, (ev_model, ev_uncached, ev_cached, ev_output, ev_time) in enumerate(events):
        ev_input = ev_uncached + ev_cached
        ev_total = ev_input + ev_output
        uncached += ev_uncached
        cached += ev_cached
        output += ev_output
        total += ev_total
        event_objs.append(UsageEvent(
            timestamp=ev_time,
            usage=TokenUsage(
                input_tokens=ev_input,
                cached_input_tokens=ev_cached,
                output_tokens=ev_output,
                total_tokens=ev_total,
            ),
            model=ev_model,
            event_id=f"{session_id}:ev-{idx}",
        ))
    first_ts = min(ts for *_, ts in events)
    last_ts = max(ts for *_, ts in events)
    provider = "claude" if tool == "claude-code" else tool
    base = _make_session(
        tool,
        session_id,
        title,
        model,
        input_tokens=uncached + cached,
        cached_tokens=cached,
        output_tokens=output,
        reported_cost=reported_cost,
    )
    return replace(
        base,
        provider=provider,
        created_at=first_ts,
        start_time=first_ts,
        end_time=last_ts,
        activity_at=last_ts,
        call_count=len(event_objs),
        events=event_objs,
    )


def _assert_no_identifiers_or_events(payload: dict, forbidden_strings: list[str]) -> None:
    serialized = json.dumps(payload, sort_keys=True)
    assert "usage_events" not in serialized
    for token in forbidden_strings:
        assert token not in serialized


def test_routing_options_returns_observed_models_and_hides_identifiers(monkeypatch) -> None:
    with TestClient(app_module.app) as client:
        empty_res = client.get("/api/routing-simulation")
    assert empty_res.status_code == 200
    assert "no-store" in empty_res.headers.get("cache-control", "")
    empty_payload = empty_res.json()
    assert empty_payload["source_models"] == []
    assert empty_payload["destination_models"] == []

    now = datetime.now(timezone.utc)
    drv = _session_with_events(
        "claude-code",
        "secret-driver-id-1",
        "Confidential Driver Title",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, now - timedelta(hours=2))],
    )
    sub = _session_with_events(
        "claude-code",
        "secret-subagent-id-2",
        "Confidential Subagent Title",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 500_000, 0, 100_000, now - timedelta(hours=1))],
    )
    codex = _session_with_events(
        "codex",
        "secret-codex-id-3",
        "Confidential Codex Title",
        "gpt-6-luna",
        [("gpt-6-luna", 1_000_000, 0, 1_000_000, now - timedelta(hours=1))],
    )
    write_usage_sessions("claude-code", [drv, sub])
    write_usage_sessions("codex", [codex])
    monkeypatch.setattr(
        session_lineage,
        "read_session_parents",
        lambda: {("claude-code", "secret-subagent-id-2"): ("claude-code", "secret-driver-id-1")},
    )

    with TestClient(app_module.app) as client:
        res = client.get("/api/routing-simulation?time_range=all")
    assert res.status_code == 200
    payload = res.json()
    _assert_no_identifiers_or_events(
        payload,
        [
            "secret-driver-id-1",
            "secret-subagent-id-2",
            "secret-codex-id-3",
            "Confidential Driver Title",
            "Confidential Subagent Title",
            "Confidential Codex Title",
        ],
    )
    by_model = {row["canonical_model"]: row for row in payload["source_models"]}
    assert by_model["Claude Opus 4.6"]["total_tokens"] == 1_800_000
    assert by_model["Claude Opus 4.6"]["call_count"] == 2
    assert by_model["Claude Opus 4.6"]["roles"] == ["driver", "subagent"]
    assert by_model["gpt-6-luna"]["total_tokens"] == 2_000_000
    assert by_model["gpt-6-luna"]["roles"] == ["driver"]
    assert [row["key"] for row in payload["destination_models"]] == [
        "claude|Claude Opus 4.6",
        "codex|gpt-6-luna",
    ]


def test_routing_scenario_role_filtering_and_lineage_failure_fallback(monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    drv = _session_with_events(
        "claude-code",
        "drv-role-1",
        "Driver Session",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, now - timedelta(hours=3))],
    )
    sub = _session_with_events(
        "claude-code",
        "sub-role-2",
        "Subagent Session",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 500_000, 0, 100_000, now - timedelta(hours=2))],
    )
    codex = _session_with_events(
        "codex",
        "codex-role-3",
        "Codex Session",
        "gpt-6-luna",
        [("gpt-6-luna", 1_000_000, 0, 1_000_000, now - timedelta(hours=1))],
    )
    write_usage_sessions("claude-code", [drv, sub])
    write_usage_sessions("codex", [codex])
    monkeypatch.setattr(
        session_lineage,
        "read_session_parents",
        lambda: {("claude-code", "sub-role-2"): ("claude-code", "drv-role-1")},
    )

    with TestClient(app_module.app) as client:
        driver_res = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=driver"
        )
        sub_res = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=subagent"
        )
        all_res = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5"
        )

    assert driver_res.status_code == sub_res.status_code == all_res.status_code == 200
    driver_data = driver_res.json()
    sub_data = sub_res.json()
    all_data = all_res.json()

    for payload in (driver_data, sub_data, all_data):
        _assert_no_identifiers_or_events(
            payload,
            ["drv-role-1", "sub-role-2", "codex-role-3", "Driver Session", "Subagent Session", "Codex Session"],
        )

    assert driver_data["ok"] is True
    assert driver_data["role"] == "driver"
    assert driver_data["lineage_available"] is True
    assert driver_data["routed"]["total_tokens"] == 1_200_000
    assert driver_data["routed"]["baseline_cost_usd"] == pytest.approx(10.0)
    assert driver_data["routed"]["simulated_cost_usd"] == pytest.approx(2.0)
    assert driver_data["untouched"]["cost_usd"] == pytest.approx(5.6)
    assert driver_data["savings_usd"] == pytest.approx(8.0)

    assert sub_data["ok"] is True
    assert sub_data["role"] == "subagent"
    assert sub_data["routed"]["total_tokens"] == 600_000
    assert sub_data["routed"]["baseline_cost_usd"] == pytest.approx(5.0)
    assert sub_data["routed"]["simulated_cost_usd"] == pytest.approx(1.0)
    assert sub_data["untouched"]["cost_usd"] == pytest.approx(10.6)
    assert sub_data["savings_usd"] == pytest.approx(4.0)

    assert all_data["ok"] is True
    assert all_data["role"] == "all"
    assert all_data["routed"]["total_tokens"] == 1_800_000
    assert all_data["savings_usd"] == pytest.approx(12.0)

    # Lineage read failure falls back to parents=None instead of 500 or guessing roles.
    def fail_lineage():
        raise RuntimeError("lineage db unreadable")

    monkeypatch.setattr(session_lineage, "read_session_parents", fail_lineage)
    with TestClient(app_module.app) as client:
        opts_no_lineage = client.get("/api/routing-simulation?time_range=all")
        all_no_lineage = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=all"
        )
        driver_no_lineage = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=driver"
        )

    assert opts_no_lineage.status_code == 200
    assert all(row["roles"] == [] for row in opts_no_lineage.json()["source_models"])

    assert all_no_lineage.status_code == 200
    assert all_no_lineage.json()["ok"] is True
    assert all_no_lineage.json()["lineage_available"] is False

    assert driver_no_lineage.status_code == 200
    assert driver_no_lineage.json()["ok"] is False
    assert driver_no_lineage.json()["status"] == "insufficient_input"
    assert driver_no_lineage.json()["lineage_available"] is False
    assert "missing_lineage" in driver_no_lineage.json()["reasons"]


def test_routing_mixed_model_session_uses_unstripped_events(monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    mixed_sub = _session_with_events(
        "claude-code",
        "mixed-sub-1",
        "Mixed Subagent",
        "Claude Opus 4.6",
        [
            ("claude-opus-4-6", 1_000_000, 0, 200_000, now - timedelta(hours=2)),
            ("claude-haiku-4-5", 500_000, 0, 100_000, now - timedelta(hours=1)),
        ],
    )
    write_usage_sessions("claude-code", [mixed_sub])
    monkeypatch.setattr(
        session_lineage,
        "read_session_parents",
        lambda: {("claude-code", "mixed-sub-1"): ("claude-code", "missing-driver")},
    )

    with TestClient(app_module.app) as client:
        opts = client.get("/api/routing-simulation?time_range=all").json()
        sim = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Sonnet+4.6&role=subagent"
        ).json()

    by_model = {row["canonical_model"]: row for row in opts["source_models"]}
    assert set(by_model) == {"Claude Opus 4.6", "Claude Haiku 4.5"}
    assert by_model["Claude Opus 4.6"]["total_tokens"] == 1_200_000
    assert by_model["Claude Haiku 4.5"]["total_tokens"] == 600_000

    assert sim["ok"] is True
    assert sim["status"] == "ok"
    assert sim["data_source"] == "sessions"
    assert sim["routed"]["total_tokens"] == 1_200_000
    assert sim["routed"]["baseline_cost_usd"] == pytest.approx(10.0)
    assert sim["routed"]["simulated_cost_usd"] == pytest.approx(6.0)
    assert sim["untouched"]["total_tokens"] == 600_000
    assert sim["untouched"]["cost_usd"] == pytest.approx(1.0)
    assert sim["savings_usd"] == pytest.approx(4.0)


def test_routing_filter_parity_with_dashboard_usage(monkeypatch) -> None:
    pinned_now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: pinned_now if now is None else now)

    claude_recent = _session_with_events(
        "claude-code",
        "c-2h",
        "Claude 2h",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, pinned_now - timedelta(hours=2))],
    )
    codex_week = _session_with_events(
        "codex",
        "x-3d",
        "Codex 3d",
        "gpt-6-luna",
        [("gpt-6-luna", 1_000_000, 0, 500_000, pinned_now - timedelta(days=3))],
    )
    # Single session whose events straddle the custom range [2026-11-15, 2026-11-25].
    agy_straddle = _session_with_events(
        "antigravity",
        "a-straddle",
        "AGY Straddle",
        "gemini-3.8-flash",
        [
            ("gemini-3.8-flash", 400_000, 0, 100_000, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)),
            ("gemini-3.8-flash", 800_000, 0, 200_000, datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)),
        ],
    )
    write_usage_sessions("claude-code", [claude_recent])
    write_usage_sessions("codex", [codex_week])
    write_usage_sessions("antigravity", [agy_straddle])
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: {})

    queries = [
        ("tool=all", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=all&time_range=all", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=all&time_range=30d", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=all&time_range=7d", "gpt-6-luna", "gpt-6-astra"),
        ("tool=all&time_range=24h", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=all&time_range=month", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=codex&time_range=30d", "gpt-6-luna", "gpt-6-astra"),
        ("tool=agy&time_range=custom&start=2026-11-15&end=2026-11-25", "gemini-3.8-flash", "Claude Haiku 4.5"),
        ("tool=claude-code&time_range=24h", "Claude Opus 4.6", "Claude Haiku 4.5"),
        ("tool=all&time_range=custom&start=2026-12-08", "Claude Opus 4.6", "Claude Haiku 4.5"),
    ]

    with TestClient(app_module.app) as client:
        for query, src_model, dst_model in queries:
            usage_res = client.get(f"/api/usage?{query}")
            opts_res = client.get(f"/api/routing-simulation?{query}")
            sim_res = client.get(
                f"/api/routing-simulation?{query}&source_model={src_model}&destination_model={dst_model}"
            )
            assert usage_res.status_code == opts_res.status_code == sim_res.status_code == 200

            usage = usage_res.json()
            opts = opts_res.json()
            sim = sim_res.json()

            assert sum(m["total_tokens"] for m in opts["source_models"]) == usage["summary"]["total_tokens"]
            assert sum(m["call_count"] for m in opts["source_models"]) == usage["summary"]["call_count"]
            usage_tokens_by_model = {m["canonical_model"]: m["total_tokens"] for m in usage["models"]}
            opts_tokens_by_model = {m["canonical_model"]: m["total_tokens"] for m in opts["source_models"]}
            assert opts_tokens_by_model == usage_tokens_by_model

            assert sim["ok"] is True, (query, sim)
            assert sim["baseline_cost_usd"] == pytest.approx(usage["summary"]["cost_cached_usd"])
            assert sim["routed"]["total_tokens"] + sim["untouched"]["total_tokens"] == usage["summary"]["total_tokens"]

        # Verify custom range sliced the straddling session to only its 2026-11-20 event (800k + 200k = 1M).
        agy_custom = client.get(
            "/api/routing-simulation?tool=agy&time_range=custom&start=2026-11-15&end=2026-11-25"
            "&source_model=gemini-3.8-flash&destination_model=Claude+Haiku+4.5"
        ).json()
        assert agy_custom["routed"]["total_tokens"] == 1_000_000
        assert agy_custom["routed"]["call_count"] == 1


def test_routing_destinations_limited_to_models_observed_in_active_window(monkeypatch) -> None:
    pinned_now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: pinned_now if now is None else now)

    # One session straddles the 7d boundary: the Opus call is outside, Haiku (two aliases) inside.
    straddle = _session_with_events(
        "claude-code",
        "straddle-1",
        "Straddle",
        "Claude Opus 4.6",
        [
            ("claude-opus-4-6", 1_000_000, 0, 0, pinned_now - timedelta(days=20)),
            ("claude-haiku-4-5", 500_000, 0, 0, pinned_now - timedelta(days=2)),
            ("Claude Haiku 4.5", 500_000, 0, 0, pinned_now - timedelta(days=1)),
        ],
    )
    codex = _session_with_events(
        "codex",
        "codex-in-window",
        "Codex",
        "gpt-6-luna",
        [
            ("gpt-6-luna", 1_000_000, 0, 0, pinned_now - timedelta(days=3)),
            ("partner-custom-v1", 250_000, 0, 0, pinned_now - timedelta(days=3)),
        ],
    )
    old_deepseek = _session_with_events(
        "claude-code",
        "ds-old",
        "Old DeepSeek",
        "deepseek-v4-pro",
        [("deepseek-v4-pro", 1_000_000, 0, 0, pinned_now - timedelta(days=40))],
    )
    write_usage_sessions("claude-code", [straddle, old_deepseek])
    write_usage_sessions("codex", [codex])
    monkeypatch.setattr(session_lineage, "read_session_parents", lambda: {})

    with TestClient(app_module.app) as client:
        week = client.get("/api/routing-simulation?tool=all&time_range=7d").json()
        everything = client.get("/api/routing-simulation?tool=all&time_range=all").json()
        empty = client.get(
            "/api/routing-simulation?tool=all&time_range=custom&start=2026-01-01&end=2026-01-02"
        ).json()
        unlisted = client.get(
            "/api/routing-simulation?tool=all&time_range=7d"
            "&source_model=Claude+Haiku+4.5&destination_model=Claude+Sonnet+4.6"
        ).json()
        identity = client.get(
            "/api/routing-simulation?tool=all&time_range=7d"
            "&source_model=Claude+Haiku+4.5&destination_model=Claude+Haiku+4.5"
        ).json()

    week_sources = {row["key"]: row for row in week["source_models"]}
    assert set(week_sources) == {"claude|Claude Haiku 4.5", "codex|gpt-6-luna", "codex|partner-custom-v1"}
    assert week_sources["claude|Claude Haiku 4.5"]["total_tokens"] == 1_000_000
    assert week_sources["codex|partner-custom-v1"]["priced"] is False
    assert week_sources["codex|partner-custom-v1"]["pricing_status"] == "unknown"
    assert [row["key"] for row in week["destination_models"]] == [
        "claude|Claude Haiku 4.5",
        "codex|gpt-6-luna",
    ]

    assert "deepseek|deepseek-v4-pro" in {row["key"] for row in everything["destination_models"]}
    assert "claude|Claude Opus 4.6" in {row["key"] for row in everything["destination_models"]}

    assert empty == {
        "source_models": [],
        "destination_models": [],
        "benchmark": {"status": "unconfigured", "version": None, "fetched_at": None},
    }

    # The scenario API still prices supported destinations that are not in the dropdown.
    assert unlisted["ok"] is True
    assert unlisted["routed"]["total_tokens"] == 1_000_000
    assert unlisted["destination"]["canonical_model"] == "Claude Sonnet 4.6"
    assert identity["ok"] is True
    assert identity["is_identity"] is True


def test_routing_invalid_parameters_rejected() -> None:
    with TestClient(app_module.app) as client:
        assert client.get("/api/routing-simulation?tool=bogus").status_code == 400
        assert client.get("/api/routing-simulation?time_range=bogus").status_code == 400
        assert client.get("/api/routing-simulation?time_range=custom").status_code == 400
        assert client.get("/api/routing-simulation?time_range=custom&start=not-a-date").status_code == 400
        assert client.get(
            "/api/routing-simulation?time_range=custom&start=2026-12-10&end=2026-12-01"
        ).status_code == 400
        assert client.get("/api/routing-simulation?role=worker").status_code == 422

        # Partial or blank scenario queries must be rejected cleanly.
        assert client.get("/api/routing-simulation?source_model=Claude+Opus+4.6").status_code == 400
        assert client.get("/api/routing-simulation?destination_model=Claude+Haiku+4.5").status_code == 400
        assert client.get("/api/routing-simulation?role=driver").status_code == 400
        assert client.get("/api/routing-simulation?role=all").status_code == 400
        assert client.get("/api/routing-simulation?source_provider=codex").status_code == 400
        assert client.get(
            "/api/routing-simulation?source_model=%20%20&destination_model=Claude+Haiku+4.5"
        ).status_code == 400
        assert client.get(
            "/api/routing-simulation?source_model=Claude+Opus+4.6&destination_model=%20%20"
        ).status_code == 400
        assert client.get(
            "/api/routing-simulation?source_model=Claude+Opus+4.6&destination_model=Claude+Haiku+4.5"
            "&source_provider=%20"
        ).status_code == 400

        # Complete scenario params with unknown destination delegate to simulator domain response.
        write_usage_sessions("codex", [_make_session(
            "codex", "valid-1", "Valid", "gpt-6-luna", input_tokens=100, cached_tokens=0, output_tokens=10,
        )])
        unknown_dest = client.get(
            "/api/routing-simulation?time_range=all&source_model=gpt-6-luna&destination_model=nonexistent-model"
        )
        assert unknown_dest.status_code == 200
        assert unknown_dest.json()["ok"] is False
        assert unknown_dest.json()["status"] == "insufficient_input"
        assert "unknown_destination_model" in unknown_dest.json()["reasons"]


def test_capability_query_validation_and_options(tmp_path, monkeypatch) -> None:
    from src.parsers import capability_snapshot

    monkeypatch.setattr(capability_snapshot, "SNAPSHOT_PATH", tmp_path / "missing.json")
    with TestClient(app_module.app) as client:
        endpoint = "/api/routing-simulation"
        options = client.get(f"{endpoint}?capability=true&time_range=all")
        assert options.status_code == 200
        assert options.json()["capability_reason"] == "snapshot_unavailable"
        for params in (
            {"source_effort": "high"},
            {"frontiercode_weight": "60"},
            {"capability": "true", "source_effort": "high"},
            {"capability": "true", "frontiercode_weight": "60"},
            {"capability": "true", "source_model": ""},
            {"capability": "true", "unknown": "value"},
        ):
            assert client.get(f"{endpoint}?{urlencode(params)}").status_code == 400
        for params in (
            {"capability": "true", "source_effort": ""},
            {"capability": "true", "destination_effort": "extreme"},
            {"capability": "true", "frontiercode_weight": "101"},
            {"capability": "true", "frontiercode_weight": "-1"},
            {"capability": "true", "frontiercode_weight": "1.5"},
        ):
            assert client.get(f"{endpoint}?{urlencode(params)}").status_code == 422
        assert client.get(f"{endpoint}?unknown=value").status_code == 200


def test_capability_options_with_unknown_provider(monkeypatch) -> None:
    from src.parsers import routing_query

    monkeypatch.setattr(routing_query, "get_filtered_unstripped_sessions", lambda *args, **kwargs: [{
        "model": "unrecognized-model", "uncached_input": 100, "total_tokens": 100, "call_count": 1,
    }])
    with TestClient(app_module.app) as client:
        response = client.get("/api/routing-simulation?capability=true&time_range=all")
    assert response.status_code == 200
    source = response.json()["source_models"][0]
    assert source["provider"] is None
    assert source["available_efforts"] == []


def test_capability_requests_do_not_fetch_benchmarks(monkeypatch) -> None:
    from src import aa_catalog

    def forbidden(*args, **kwargs):
        raise AssertionError("capability requests must stay offline")

    write_usage_sessions("codex", [_make_session(
        "codex", "offline-1", "Offline", "gpt-6-luna", input_tokens=100, cached_tokens=0, output_tokens=10,
    )])
    monkeypatch.setattr(app_module, "refresh_pricing", forbidden)
    monkeypatch.setattr(aa_catalog, "get_catalog", forbidden)
    with TestClient(app_module.app) as client:
        endpoint = "/api/routing-simulation?capability=true&time_range=all"
        assert client.get(endpoint).status_code == 200
        response = client.get(endpoint + "&source_model=gpt-6-luna&destination_model=gpt-6-luna")
        assert response.status_code == 200
        assert response.json()["assessment"]["status"] == "comparable"


def test_capability_options_load_cached_pricing_on_cold_start(tmp_path, monkeypatch) -> None:
    import src.pricing as pricing
    from src import aa_catalog
    from src.litellm_pricing import build_index
    from test_pricing_refresh import make_feed_fixture

    cache = tmp_path / "pricing.json"
    feed = make_feed_fixture(**{
        "gpt-6.2-sol": {
            "litellm_provider": "openai",
            "mode": "chat",
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000002,
        },
    })
    pricing._write_pricing_cache(cache, build_index(feed), datetime.now(timezone.utc).isoformat())
    monkeypatch.setenv("AI_USAGE_PRICING_CACHE", str(cache))
    monkeypatch.setattr(pricing, "_PRICING_STATES", {})
    monkeypatch.setattr(pricing, "_PRICING_INDEX_BY_KEY", {})
    monkeypatch.setattr(pricing, "_ACTIVE_PRICING_CACHE_KEY", None)
    monkeypatch.setattr(pricing, "_USED_MODELS", set())
    monkeypatch.setattr(pricing, "_APPLIED_PAIRS_VERSION", {})
    monkeypatch.setattr(pricing.PRICING_CATALOG, "_entries", deepcopy(pricing.PRICING_CATALOG._entries))
    monkeypatch.setattr(pricing, "MODEL_PRICING", deepcopy(pricing.MODEL_PRICING))
    monkeypatch.setattr(pricing, "_PRICING_INDEX_VERSION", pricing._PRICING_INDEX_VERSION)

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected external refresh")

    monkeypatch.setattr(app_module, "refresh_pricing", forbidden)
    monkeypatch.setattr(aa_catalog, "get_catalog", forbidden)
    monkeypatch.setattr(pricing, "urlopen", forbidden)
    write_usage_sessions("codex", [_make_session(
        "codex", "cold-sol", "Cold", "gpt-6.2-sol", input_tokens=100, cached_tokens=0, output_tokens=10,
    )])
    with TestClient(app_module.app) as client:
        response = client.get("/api/routing-simulation?capability=true&time_range=all")
    assert response.status_code == 200
    assert any(row["canonical_model"] == "gpt-6.2-sol" for row in response.json()["destination_models"]), response.json()


def test_capability_options_and_scenario_dispatch(tmp_path, monkeypatch) -> None:
    from src.parsers import capability_snapshot

    monkeypatch.setenv("HOME", str(tmp_path))
    snapshot = tmp_path / ".config/ai-usage-dashboard/capabilities.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps({
        "date": "2026-12-01", "source": "synthetic", "units": "percentage_points",
        "versions": {"intelligence": "5.0.2", "frontiercode": "2.0", "terminalbench": "4.1"},
        "rows": [{"provider": "codex", "model": "gpt-6-luna", "effort": "high",
                  "intelligence": 50, "frontiercode": 40, "terminalbench": 60, "cost_per_task": 4}],
    }))
    snapshot.chmod(0o600)
    monkeypatch.setattr(capability_snapshot, "SNAPSHOT_PATH", snapshot)
    write_usage_sessions("codex", [
        _make_session("codex", "capability-1", "Scenario", "gpt-6-luna", input_tokens=100, cached_tokens=0, output_tokens=10),
        _make_session("codex", "capability-2", "Unknown", "unknown-model", input_tokens=100, cached_tokens=0, output_tokens=10),
    ])
    with TestClient(app_module.app) as client:
        endpoint = "/api/routing-simulation"
        options = client.get(f"{endpoint}?capability=true&time_range=all").json()
        assert options["capability_reason"] is None
        model = next(row for row in options["source_models"] if row["canonical_model"] == "gpt-6-luna")
        assert model["available_efforts"] == ["high"]
        assert model["default_effort"] == "high"
        params = {"time_range": "all", "source_model": "gpt-6-luna", "destination_model": "gpt-6-luna"}
        legacy = client.get(f"{endpoint}?{urlencode(params)}").json()
        result = client.get(f"{endpoint}?{urlencode({**params, 'capability': 'true'})}").json()
        assert {k: v for k, v in result.items() if k not in ("assessment", "benchmark", "legacy_benchmark")} == {
            k: v for k, v in legacy.items() if k != "benchmark"
        }
        assert result["status"] == "partial"
        assert result["excluded"]["by_reason"]["unknown_price"]["total_tokens"] == 110
        assert result["assessment"]["inputs"]["frontiercode_weight"] == 60
        assert result["assessment"]["inputs"]["source_effort"] == "high"
        assert result["assessment"]["coverage"]["partial"] is False
        assert result["assessment"]["coverage"]["excluded"] is False
        weighted = client.get(f"{endpoint}?{urlencode({**params, 'capability': 'true', 'frontiercode_weight': '0'})}").json()
        assert weighted["assessment"]["inputs"]["frontiercode_weight"] == 0
        snapshot.unlink()
        missing = client.get(f"{endpoint}?{urlencode({**params, 'capability': 'true'})}").json()["assessment"]
        assert missing["status"] == "unassessed"
        assert missing["reason"] == "snapshot_unavailable"
        assert missing["credited_savings_usd"] is None


def test_capability_legacy_fallback_matches_cost_only_task_costs(monkeypatch) -> None:
    from src import aa_catalog

    key = aa_catalog.aa_key_path()
    key.parent.mkdir(parents=True)
    key.write_text("test-key", encoding="utf-8")
    rows = ({"name": "Claude Opus 4.6 (high)", "slug": "opus", "cost_per_task": 4.0},
            {"name": "Claude Sonnet 4.6 (high)", "slug": "sonnet", "cost_per_task": 1.0})
    aa_catalog._write_cache(aa_catalog.aa_cache_path(), aa_catalog._CatalogData(
        rows=rows, version="4.1", fetched_at=aa_catalog._now_epoch(),
    ))
    monkeypatch.setattr(aa_catalog, "_STATES", {})
    monkeypatch.setattr(aa_catalog, "urlopen", lambda *args, **kwargs: pytest.fail("unexpected AA fetch"))
    write_usage_sessions("claude-code", [_make_session(
        "claude-code", "fallback-1", "Fallback", "Claude Opus 4.6",
        input_tokens=1_000_000, cached_tokens=0, output_tokens=100_000,
    )])
    params = urlencode({"time_range": "all", "source_model": "Claude Opus 4.6", "destination_model": "Claude Sonnet 4.6"})
    with TestClient(app_module.app) as client:
        legacy = client.get(f"/api/routing-simulation?{params}").json()
        result = client.get(f"/api/routing-simulation?{params}&capability=true").json()
    assert legacy["estimate"]["method"] == "task", (legacy["estimate"], legacy["benchmark"])
    for field in ("estimate", "baseline_cost_usd", "simulated_cost_usd", "savings_usd", "savings_pct", "routed", "untouched"):
        assert result[field] == legacy[field], field
    assert result["benchmark"]["version"] != "4.1"
    assert result["legacy_benchmark"] == legacy["benchmark"]


def test_routing_simulation_does_not_mutate_usage_cache_db_or_config(monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    drv = _session_with_events(
        "claude-code",
        "cache-drv",
        "Cache Driver",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, now - timedelta(hours=2))],
    )
    sub = _session_with_events(
        "claude-code",
        "cache-sub",
        "Cache Subagent",
        "Claude Opus 4.6",
        [("claude-opus-4-6", 500_000, 0, 100_000, now - timedelta(hours=1))],
    )
    write_usage_sessions("claude-code", [drv, sub])
    monkeypatch.setattr(
        session_lineage,
        "read_session_parents",
        lambda: {("claude-code", "cache-sub"): ("claude-code", "cache-drv")},
    )

    db_path = Path(resolve_db_path())
    db_bytes_before = db_path.read_bytes()
    catalog_before = PRICING_CATALOG.entries()
    model_pricing_before = deepcopy(MODEL_PRICING)

    with TestClient(app_module.app) as client:
        usage_full_before = client.get("/api/usage?tool=all&time_range=all")
        usage_summary_before = client.get("/api/usage?tool=all&time_range=30d&view=summary")
        pricing_before = client.get("/api/pricing")
        assert usage_full_before.status_code == usage_summary_before.status_code == pricing_before.status_code == 200

        cache_keys_before = list(app_module._USAGE_RESPONSE_CACHE.keys())
        cache_etags_before = {k: v.etag for k, v in app_module._USAGE_RESPONSE_CACHE.items()}

        assert client.get("/api/routing-simulation?time_range=all").status_code == 200
        assert client.get("/api/routing-simulation?time_range=7d").status_code == 200
        assert client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=driver"
        ).status_code == 200
        assert client.get(
            "/api/routing-simulation?time_range=30d&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5&role=subagent"
        ).status_code == 200

        usage_full_after = client.get("/api/usage?tool=all&time_range=all")
        usage_summary_after = client.get("/api/usage?tool=all&time_range=30d&view=summary")
        pricing_after = client.get("/api/pricing")

    assert usage_full_after.json() == usage_full_before.json()
    assert usage_summary_after.json() == usage_summary_before.json()
    assert usage_full_after.headers["etag"] == usage_full_before.headers["etag"]
    assert pricing_after.json() == pricing_before.json()
    assert list(app_module._USAGE_RESPONSE_CACHE.keys()) == cache_keys_before
    assert {k: v.etag for k, v in app_module._USAGE_RESPONSE_CACHE.items()} == cache_etags_before
    assert db_path.read_bytes() == db_bytes_before
    assert PRICING_CATALOG.entries() == catalog_before
    assert MODEL_PRICING == model_pricing_before
    assert all(
        "usage_events" in session
        for snapshot in aggregator._SESSION_CACHE.values()
        for session in snapshot.sessions
    )
