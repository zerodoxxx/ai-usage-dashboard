"""HTTP usage views: the summary and full responses, and the paged sessions endpoint."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

import src.app as app_module
from src.parsers import session_lineage
from src.usage_store import read_session_identities, write_usage_sessions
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


def test_usage_sessions_match_all_metadata_words(tmp_path, monkeypatch, pinned_usage) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as connection:
        connection.executescript("""
            CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT);
            INSERT INTO thread_spawn_edges VALUES
                ('driver', 'matching-child'), ('driver', 'partial-child'),
                ('other-driver', 'other-child');
        """)

    sessions = []
    for index, (session_id, title, model) in enumerate((
        ("driver", "Main session", "gpt-6-luna"),
        ("matching-child", "Agent routing for A2A", "gpt-6-luna"),
        ("partial-child", "A2A work", "gpt-6-luna"),
        ("other-driver", "A2A work", "gpt-6-luna"),
        ("other-child", "Agent work", "gpt-6-luna"),
        ("field-match", "A2A work", "agent-luna"),
    )):
        session = _make_session("codex", session_id, title, model, input_tokens=10, cached_tokens=0, output_tokens=1)
        timestamp = datetime(2025, 1, index + 1, tzinfo=timezone.utc)
        sessions.append(replace(
            session, created_at=timestamp, start_time=timestamp, end_time=timestamp, activity_at=timestamp,
            events=[replace(session.events[0], timestamp=timestamp)],
        ))
    write_usage_sessions("codex", sessions)

    with TestClient(app_module.app) as client:
        endpoint = "/api/usage/sessions?tool=codex&time_range=all"
        flat = client.get(f"{endpoint}&q=++A2a+++AGENT++").json()
        assert {row["id"] for row in flat["sessions"]} == {"matching-child", "field-match"}
        grouped = client.get(f"{endpoint}&q=++A2a+++AGENT++&grouped=true&include_children=true").json()
        assert grouped["total"] == 2
        grouped_rows = {row["id"]: row for row in grouped["sessions"]}
        assert set(grouped_rows) == {"driver", "field-match"}
        assert [row["id"] for row in grouped_rows["driver"]["children"]] == ["matching-child", "partial-child"]


def test_usage_sessions_validates_filters_and_paging(pinned_usage) -> None:
    with TestClient(app_module.app) as client:
        assert client.get("/api/usage/sessions?limit=101").status_code == 422
        assert client.get("/api/usage/sessions?offset=-1").status_code == 422
        assert client.get("/api/usage/sessions?limit=0").status_code == 422
        assert client.get("/api/usage?view=bogus").status_code == 422
        assert client.get("/api/usage/sessions?time_range=bogus").status_code == 400
        assert client.get("/api/usage?time_range=bogus").status_code == 400


def test_grouped_usage_sessions_search_and_paginate_drivers(monkeypatch, pinned_usage) -> None:
    endpoint = "/api/usage/sessions?time_range=all"
    driver = _make_session(
        "codex", "driver", "Main session", "gpt-6-luna",
        input_tokens=20, cached_tokens=0, output_tokens=2,
    )
    child = _make_session(
        "codex", "subagent", "Needle worker", "gpt-6-luna",
        input_tokens=10, cached_tokens=0, output_tokens=1,
    )
    unrelated = _make_session(
        "codex", "unrelated", "Unrelated session", "gpt-6-luna",
        input_tokens=5, cached_tokens=0, output_tokens=1,
    )
    write_usage_sessions("codex", [driver, child, unrelated])
    monkeypatch.setattr("src.parsers.session_lineage.read_session_parents", lambda: {
        ("codex", "subagent"): ("codex", "driver"),
    })

    with TestClient(app_module.app) as client:
        flat = client.get(endpoint).json()
        assert flat["total"] == 3
        assert {row["id"] for row in flat["sessions"]} == {"driver", "subagent", "unrelated"}

        first = client.get(f"{endpoint}&grouped=true&limit=1").json()
        second = client.get(f"{endpoint}&grouped=true&limit=1&offset=1").json()
        assert first["total"] == second["total"] == 2
        assert len(first["sessions"]) == len(second["sessions"]) == 1
        rows = {row["id"]: row for row in first["sessions"] + second["sessions"]}
        assert set(rows) == {"driver", "unrelated"}
        assert rows["driver"]["title"] == "Main session"
        assert rows["driver"]["total_tokens"] == 33
        assert [(row["title"], row["total_tokens"]) for row in rows["driver"]["breakdown"]] == [
            ("Driver", 22), ("Codex subagents", 11),
        ]
        assert rows["unrelated"]["title"] == unrelated.title
        assert rows["unrelated"]["total_tokens"] == 6
        assert "usage_events" not in rows["driver"]
        assert client.get(f"{endpoint}&grouped=true&q=NEEDLE").json()["sessions"] == [rows["driver"]]
        assert all("children" not in row for row in rows.values())
        opt_first = client.get(f"{endpoint}&grouped=true&include_children=true&limit=1").json()
        opt_second = client.get(f"{endpoint}&grouped=true&include_children=true&limit=1&offset=1").json()
        assert opt_first["total"] == opt_second["total"] == 2
        opt_rows = {row["id"]: row for row in opt_first["sessions"] + opt_second["sessions"]}
        assert opt_rows["driver"]["total_tokens"] == 33
        assert [(row["id"], row["title"]) for row in opt_rows["driver"]["children"]] == [
            ("subagent", "Needle worker"),
        ]
        assert "usage_events" not in opt_rows["driver"]["children"][0]
        assert client.get(f"{endpoint}&grouped=true&include_children=true&q=NEEDLE").json()["sessions"] == [opt_rows["driver"]]
        assert client.get(f"{endpoint}&include_children=true").json() == flat


def test_grouped_usage_sessions_find_inactive_cross_provider_driver(monkeypatch, pinned_usage) -> None:
    def session(provider, session_id, title, model, timestamp, input_tokens):
        row = _make_session(
            provider, session_id, title, model,
            input_tokens=input_tokens, cached_tokens=0, output_tokens=1,
        )
        return replace(
            row, created_at=timestamp, start_time=timestamp, end_time=timestamp, activity_at=timestamp,
            events=[replace(row.events[0], timestamp=timestamp)],
        )

    driver = session(
        "claude-code", "driver", "Older Claude driver", "claude-opus-5-5",
        datetime(2025, 1, 1, 12, tzinfo=timezone.utc), 100,
    )
    child = session(
        "codex", "subagent", "Current Codex worker", "gpt-6-luna",
        datetime(2025, 3, 15, 12, tzinfo=timezone.utc), 20,
    )
    write_usage_sessions("claude-code", [driver])
    write_usage_sessions("codex", [child])
    monkeypatch.setattr("src.parsers.session_lineage.read_session_parents", lambda: {
        ("codex", "subagent"): ("claude-code", "driver"),
    })

    with TestClient(app_module.app) as client:
        endpoint = "/api/usage/sessions?grouped=true&time_range=custom&start=2025-03-14&end=2025-03-16"
        for tool in ("codex", "all"):
            page = client.get(f"{endpoint}&tool={tool}&q=older+claude").json()
            assert page["total"] == 1
            row, = page["sessions"]
            assert (row["id"], row["title"], row["tool"], row["model"]) == (
                driver.id, driver.title, "claude-code", driver.model,
            )
            assert row["total_tokens"] == 21
            assert [(entry["title"], entry["total_tokens"]) for entry in row["breakdown"]] == [
                ("Codex subagents", 21),
            ]
        filtered = client.get("/api/usage/sessions?grouped=true&time_range=all&tool=codex").json()
        assert filtered["sessions"][0]["total_tokens"] == 21


def test_session_identity_lookup_accepts_legacy_antigravity_store(tmp_path) -> None:
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE sessions (session_id TEXT, model TEXT, title TEXT)")
        connection.execute("INSERT INTO sessions VALUES ('driver', 'legacy-model', 'Legacy Antigravity')")
        connection.commit()
    finally:
        connection.close()

    assert read_session_identities([("antigravity", "driver"), ("codex", "driver")], db_path) == {
        ("antigravity", "driver"): {
            "id": "driver", "tool": "antigravity", "model": "legacy-model", "title": "Legacy Antigravity",
        },
    }
