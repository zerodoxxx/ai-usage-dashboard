"""HTTP usage views: the summary and full responses, and the paged sessions endpoint."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

import src.app as app_module
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient, _make_session


@pytest.fixture
def pinned_usage(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    real_key = app_module.usage_cache_key

    def fixed_minute(*args, **kwargs):
        key = real_key(*args, **kwargs)
        return key._replace(minute=1) if key is not None else None

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)


def test_usage_summary_and_full_have_isolated_cache_keys(monkeypatch, pinned_usage) -> None:
    write_usage_sessions("codex", [_make_session(
        "codex", "view-1", "One", "gpt-6-luna",
        input_tokens=1_000, cached_tokens=0, output_tokens=100, reported_cost=0.5,
    )])
    build = Mock(wraps=app_module.get_tool_usage)
    monkeypatch.setattr(app_module, "get_tool_usage", build)
    with TestClient(app_module.app) as client:
        full_response = client.get("/api/usage?tool=codex&time_range=all")
        summary_response = client.get("/api/usage?tool=codex&time_range=all&view=summary")
        assert full_response.status_code == summary_response.status_code == 200
        full, summary = full_response.json(), summary_response.json()
        assert "sessions" in full and "tool_costs" not in full
        assert "tool_costs" in summary and "sessions" not in summary
        assert [call.kwargs["include_sessions"] for call in build.call_args_list] == [True, False]

        # Each view is cached under its own key, so repeats of either one never rebuild.
        assert client.get("/api/usage?tool=codex&time_range=all").json() == full
        assert client.get("/api/usage?tool=codex&time_range=all&view=summary").json() == summary
    assert build.call_count == 2


def test_usage_sessions_endpoint_paginates_and_searches_all_matches(pinned_usage) -> None:
    write_usage_sessions("codex", [_make_session(
        "codex", f"page-{index:03d}", f"Needle {index}" if index < 110 else f"Plain {index}", "gpt-6-luna",
        input_tokens=10, cached_tokens=0, output_tokens=1,
    ) for index in range(130)])
    with TestClient(app_module.app) as client:
        first = client.get("/api/usage/sessions?tool=codex&time_range=all&q=NEEDLE").json()
        assert first["tool"] == "codex"
        assert first["time_range"] == "all"
        assert first["total"] == 110
        assert first["offset"] == 0 and first["limit"] == 100
        assert len(first["sessions"]) == 100
        assert all("needle" in session["title"].lower() for session in first["sessions"])

        tail = client.get("/api/usage/sessions?tool=codex&time_range=all&q=needle&offset=100&limit=100").json()
        assert tail["total"] == 110
        assert tail["offset"] == 100
        assert len(tail["sessions"]) == 10
        ids = {session["id"] for session in first["sessions"]} | {session["id"] for session in tail["sessions"]}
        assert len(ids) == 110

        assert client.get("/api/usage/sessions?tool=codex&time_range=all&q=absent").json()["total"] == 0


def test_usage_sessions_validates_filters_and_paging(pinned_usage) -> None:
    with TestClient(app_module.app) as client:
        assert client.get("/api/usage/sessions?limit=101").status_code == 422
        assert client.get("/api/usage/sessions?offset=-1").status_code == 422
        assert client.get("/api/usage/sessions?limit=0").status_code == 422
        assert client.get("/api/usage?view=bogus").status_code == 422
        assert client.get("/api/usage/sessions?time_range=bogus").status_code == 400
        assert client.get("/api/usage?time_range=bogus").status_code == 400
