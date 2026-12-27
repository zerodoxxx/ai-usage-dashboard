from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.parsers.restart_cache import LandingCache, MonthCache
from src.pricing import PricingCatalog, PricingRates

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


@pytest.fixture
def cache_setup(tmp_path):
    db = tmp_path / "usage.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE sample (x INTEGER)")
    catalog = PricingCatalog()
    catalog.register("codex", "example", PricingRates(1, .1, 2))
    def cache(revision="revision"):
        return LandingCache(db, catalog, catalog.version, timezone.utc, store_revision=revision)
    data = {
        "summary": {"total_tokens": 10, "uncached_input": 5, "cached_input": 3, "total_input": 8,
                    "cache_write": 0, "output": 2, "reasoning_output": 0, "cost_cached_usd": 0.2,
                    "cost_uncached_usd": 0.3, "savings_usd": 0.1, "total_cost_usd": 0.2,
                    "cache_hit_rate": 37.5, "session_count": 1, "call_count": 1,
                    "unpriced_model_count": 0, "cost_complete": True, "unpriced_models": [],
                    "estimate_coverage": {"estimated_tokens": 0, "total_tokens": 10,
                                          "estimated_pct": 0.0, "unknown_tokens": 0},
                    "cost_split_usd": {"cache_read": 0.1, "cache_write": 0, "input": .05, "output": .05}},
        "landing": {"models": [{"key": "codex|example", "model": "example", "tool": "codex", "provider": "codex",
                                "total_tokens": 10, "cached_input": 3, "call_count": 1, "est_cost_cached_usd": .2,
                                "estimated": False, "token_source": "reported", "unpriced": False,
                                "priced": True, "cost_available": True,
                                "tools": [{"tool": "codex", "total_tokens": 10, "call_count": 1, "cost_cached_usd": .2}]}],
                    "timeline": [{"date": f"2026-12-{day:02d}", "total_tokens": 10, "call_count": 1, "cost_cached_usd": .2} for day in range(1, 16)],
                    "timeline_by_model": {"codex|example": [{"total_tokens": 10, "cached_input": 3} for _ in range(15)]},
                    "model_index": {"codex|example": {"tool": "codex", "model": "example"}}},
    }
    return db, catalog, cache, data


def test_roundtrip_and_current_revision(cache_setup):
    db, catalog, factory, data = cache_setup
    assert factory().save(data, NOW, is_current=lambda: True)
    assert factory().load(NOW + timedelta(minutes=2)) == data
    assert factory("different").load(NOW) is None
    assert factory().load(NOW - timedelta(seconds=1)) is None
    assert factory().load(NOW + timedelta(days=1)) is None
    assert LandingCache(db, catalog, catalog.version, timezone(timedelta(hours=2)), store_revision="revision").load(NOW) is None
    catalog.register("codex", "example", PricingRates(2, .1, 2))
    assert factory().load(NOW) is None


def test_private_file_and_corruption_rejected(cache_setup):
    _, _, factory, data = cache_setup
    assert factory().save(data, NOW, is_current=lambda: True)
    path = Path(os.environ["XDG_CACHE_HOME"]) / "ai-usage-dashboard" / "priced-month.cache"
    raw = path.read_bytes()
    path.chmod(0o644)
    assert factory().load(NOW) is None
    path.chmod(0o600)
    path.write_bytes(raw[:-1])
    assert factory().load(NOW) is None


def test_rejects_private_fields_and_stale_write(cache_setup):
    _, _, factory, data = cache_setup
    data["landing"]["models"][0]["title"] = "private"
    assert not factory().save(data, NOW, is_current=lambda: True)
    del data["landing"]["models"][0]["title"]
    assert not factory().save(data, NOW, is_current=lambda: False)


def test_legacy_and_landing_formats_do_not_cross_load(cache_setup):
    db, catalog, factory, data = cache_setup
    assert factory().save(data, NOW, is_current=lambda: True)
    legacy = MonthCache(db, catalog, catalog.version, timezone.utc, store_revision="revision")
    assert legacy.load({}) == {}


def test_schema_change_and_unsafe_path_are_rejected(cache_setup, tmp_path):
    db, _, factory, data = cache_setup
    assert factory().save(data, NOW, is_current=lambda: True)
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE changed (id INTEGER)")
    assert factory().load(NOW) is None
    assert factory().save(data, NOW, is_current=lambda: True)
    path = Path(os.environ["XDG_CACHE_HOME"]) / "ai-usage-dashboard" / "priced-month.cache"
    target = tmp_path / "symlink-target"
    path.rename(target)
    path.symlink_to(target)
    assert factory().load(NOW) is None


def test_missing_fields_and_non_finite_numbers_are_rejected(cache_setup):
    _, _, factory, data = cache_setup
    data["summary"]["cost_cached_usd"] = float("nan")
    assert not factory().save(data, NOW, is_current=lambda: True)
    data["summary"]["cost_cached_usd"] = 1.0
    del data["landing"]["timeline_by_model"]
    assert not factory().save(data, NOW, is_current=lambda: True)
