"""HTTP coverage for simulator benchmark integration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from urllib.request import OpenerDirector

import pytest

import src.app as app_module
from src.usage_store import write_usage_sessions
from test_routing_api import _session_with_events
from test_store_read_path import TestClient


def test_unconfigured_benchmark_uses_token_fallback(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    now = datetime.now(timezone.utc)
    session = _session_with_events(
        "claude-code", "unconfigured-session", "session", "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, now)],
    )
    write_usage_sessions("claude-code", [session])
    with TestClient(app_module.app) as client:
        options = client.get("/api/routing-simulation?time_range=all")
        assert options.status_code == 200
        assert options.json()["benchmark"]["status"] == "unconfigured"
        scenario = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5"
        )

    assert options.status_code == scenario.status_code == 200
    assert scenario.json()["benchmark"]["status"] == "unconfigured"
    assert scenario.json()["estimate"]["method"] == "tokens"


def test_benchmark_task_estimate_through_http(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    key_path = Path.home() / ".config" / "ai-usage-dashboard" / "artificial-analysis.key"
    key_path.parent.mkdir(parents=True)
    key_path.write_text("test-key", encoding="utf-8")
    data = {
        "intelligence_index_version": 5,
        "pagination": {"page": 1, "total_pages": 1, "has_more": False},
        "data": [
            {
                "name": name,
                "slug": slug,
                "artificial_analysis_intelligence_index_cost": {
                    "cost_per_task": {"total_cost": cost}
                },
            }
            for name, slug, cost in [
                ("Claude Opus 4.6 (High, Default Fallback)", "claude-opus-4-6-high", 2.0),
                ("Claude Opus 4.6 (Medium)", "claude-opus-4-6-medium", 3.0),
                ("Claude Haiku 4.5 (High, Default Fallback)", "claude-haiku-4-5-high", 0.5),
                ("Claude Haiku 4.5 (Medium)", "claude-haiku-4-5-medium", 0.9),
                ("GPT-6 Luna (High)", "gpt-6-luna-high", 0.5),
                ("GPT-6 Luna (Medium)", "gpt-6-luna-medium", 0.8),
            ]
        ],
    }
    requests = []

    class Response:
        status = 200
        code = 200
        headers = Message()

        def read(self, size=-1):
            return json.dumps(data).encode()[:size] if size >= 0 else json.dumps(data).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def getcode(self):
            return 200

        def info(self):
            return self.headers

        def geturl(self):
            return "https://artificialanalysis.ai/api/v2/language/models/free?page=1"

    def open_mock(_opener, request, *args, **kwargs):
        requests.append(request)
        return Response()

    monkeypatch.setattr(OpenerDirector, "open", open_mock)
    now = datetime.now(timezone.utc)
    session = _session_with_events(
        "claude-code", "private-session", "private-title", "Claude Opus 4.6",
        [("claude-opus-4-6", 1_000_000, 0, 200_000, now)],
    )
    write_usage_sessions("claude-code", [session])
    codex = replace(
        _session_with_events(
            "codex", "private-codex", "private-codex-title", "gpt-6-luna",
            [("gpt-6-luna", 1_000_000, 0, 1_000_000, now)],
            reported_cost=9.50,
        ),
        reasoning_effort="medium",
    )
    write_usage_sessions("codex", [codex])

    with TestClient(app_module.app) as client:
        options = client.get("/api/routing-simulation?time_range=all")
        assert options.status_code == 200
        assert options.json()["benchmark"]["status"] == "fresh"
        scenario = client.get(
            "/api/routing-simulation?time_range=all&source_model=Claude+Opus+4.6"
            "&destination_model=Claude+Haiku+4.5"
        )
        codex_scenario = client.get(
            "/api/routing-simulation?time_range=all&source_model=gpt-6-luna"
            "&destination_model=Claude+Opus+4.6"
        )

    assert scenario.status_code == 200
    payload = scenario.json()
    assert payload["benchmark"]["version"] == "5"
    assert payload["estimate"]["method"] == "task"
    assert payload["estimate"]["source_name"] == "Claude Opus 4.6 (High, Default Fallback)"
    assert payload["estimate"]["destination_name"] == "Claude Haiku 4.5 (High, Default Fallback)"
    assert payload["routed"]["simulated_cost_usd"] == pytest.approx(
        payload["routed"]["baseline_cost_usd"] / 4, abs=0.000001
    )
    assert set(payload["benchmark"]) == {"status", "version", "fetched_at"}
    assert "test-key" not in scenario.text
    assert "private-session" not in scenario.text
    assert "private-title" not in scenario.text
    assert requests
    assert requests[0].get_header("X-api-key") == "test-key"
    assert len(requests) == 1
    request = requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == "https://artificialanalysis.ai/api/v2/language/models/free?page=1"
    assert request.data is None
    headers = str(request.header_items()).lower()
    for private in ("private-session", "private-title", "private-codex", "claude opus 4.6", "gpt-6-luna"):
        assert private not in headers

    assert codex_scenario.status_code == 200
    codex_payload = codex_scenario.json()
    assert codex_payload["estimate"]["method"] == "task"
    assert codex_payload["estimate"]["source_name"] == "GPT-6 Luna (High)"
    assert codex_payload["estimate"]["destination_name"] == "Claude Opus 4.6 (High, Default Fallback)"
    assert codex_payload["routed"]["baseline_cost_usd"] == pytest.approx(0.60)
    assert codex_payload["routed"]["simulated_cost_usd"] == pytest.approx(2.40)
    assert codex_payload["untouched"]["cost_usd"] == pytest.approx(
        payload["routed"]["baseline_cost_usd"]
    )


def test_dashboard_and_usage_do_not_load_benchmark_client():
    script = """
import sys
import src.app as app_module
from test_store_read_path import TestClient
app_module.refresh_pricing = lambda: None
with TestClient(app_module.app) as client:
    assert client.get('/').status_code == 200
    assert client.get('/api/usage').status_code == 200
assert 'src.aa_catalog' not in sys.modules
assert 'src.parsers.task_costs' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": "test:."},
    )
    assert result.returncode == 0, result.stderr
