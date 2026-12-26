"""A response must describe a committed set of usage rows, even under writes."""

import sqlite3
from contextlib import closing

import pytest

from src import app, usage_store
from src.parsers.store_source import StoreUsageSource
from test_store_read_path import TestClient, _make_session


@pytest.mark.parametrize("endpoint", ["/api/usage", "/api/usage/sessions"])
def test_atomic_provider_correction_during_every_read(monkeypatch, endpoint):
    monkeypatch.setattr(app, "refresh_pricing", lambda: None)
    for provider, model, tokens in [
        ("claude-code", "claude-sonnet-4-5", 200),
        ("codex", "gpt-6-luna", 100),
    ]:
        usage_store.write_usage_sessions(provider, [_make_session(
            provider, provider, provider, model, input_tokens=tokens, cached_tokens=0, output_tokens=0,
        )])

    # Run a real second SQLite connection at the boundary between provider
    # reads. Every committed revision contains exactly 300 tokens.
    read = StoreUsageSource.extract_sessions_by_ids
    corrections = 0

    def read_and_correct(self, ids):
        nonlocal corrections
        result = read(self, ids)
        if self.key == "claude-code":
            with closing(sqlite3.connect(usage_store.resolve_db_path())) as writer, writer:
                for table in ("sessions", "token_events"):
                    writer.execute(
                        f"UPDATE {table} SET input_tokens=300-input_tokens, total_tokens=300-total_tokens"
                    )
            corrections += 1
        return result

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", read_and_correct)
    with TestClient(app.app) as client:
        response = client.get(f"{endpoint}?tool=all&time_range=all")
        assert response.status_code == 200
        payload = response.json()
        assert corrections
        assert sorted(row["total_tokens"] for row in payload["sessions"]) == [100, 200]
        if endpoint == "/api/usage":
            assert payload["summary"]["total_tokens"] == 300
            assert corrections == app._USAGE_BUILD_ATTEMPTS
        # A fresh read after the writer stops must see the latest commit.
        monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", read)
        current = client.get(f"{endpoint}?tool=all&time_range=all").json()
        assert {row["tool"]: row["total_tokens"] for row in current["sessions"]} == {
            "claude-code": 100 if corrections % 2 else 200,
            "codex": 200 if corrections % 2 else 100,
        }
