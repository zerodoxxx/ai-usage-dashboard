"""The monthly cache stores disposable computations, scoped to current inputs."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.parsers import aggregator, restart_cache
from src.parsers.store_source import antigravity_store_source, claude_store_source, session_sort_key
from src.pricing import PricingCatalog, PricingRates
from src.usage_store import read_usage_session_markers, read_usage_sessions, write_usage_sessions
from test_store_read_path import _make_session

pytestmark = pytest.mark.skipif(
    not restart_cache._supports_private_cache(), reason="Private disk cache requires POSIX file checks",
)


@pytest.fixture
def monthly_entries(tmp_path, monkeypatch):
    db_path = tmp_path / "usage.db"
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    tz = ZoneInfo("America/New_York")
    monkeypatch.setattr(aggregator, "local_timezone", lambda: tz)
    rates = PricingRates(1, 0.1, 3)
    peak_rates = PricingRates(2, 0.2, 6)
    catalog = PricingCatalog()
    catalog.register("openai", "gpt-6-luna", peak_rates, aliases=("luna",), off_peak_rates=rates)
    catalog.register("openai", "gpt-6-sol", peak_rates, exact_only=True)
    monkeypatch.setattr(aggregator, "PRICING_CATALOG", catalog)
    first = _make_session("codex", "private-first-id", "private title", "gpt-6-luna",
                          input_tokens=1000, cached_tokens=200, output_tokens=300)
    first.metadata["private-field"] = "private payload"
    time = datetime(2026, 11, 1, 1, 30, tzinfo=tz, fold=1)
    first.created_at = first.start_time = first.activity_at = first.end_time = time
    first.events[0].timestamp = time
    second = _make_session("codex", "private-second-id", "private title 2", "gpt-6-sol",
                           input_tokens=3000, cached_tokens=400, output_tokens=500, reported_cost=2.3)
    write_usage_sessions("codex", [first, second], db_path=db_path)
    markers = {("codex", original): marker for _, original, marker in read_usage_session_markers("codex", db_path=db_path)}
    entries = {}
    for session in read_usage_sessions("codex", db_path=db_path):
        key = ("codex", session.id)
        entries[key] = aggregator._SessionEntry(
            markers[key], aggregator._session_entry_context(), aggregator._serialize_extracted_session(session),
            frozenset(aggregator._session_used_models(session)), session_sort_key(session),
        )
    return db_path, cache_home, catalog, tz, markers, entries


def test_reuses_only_current_sessions_and_omits_private_fields(monthly_entries, monkeypatch):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    with monkeypatch.context() as m:
        m.setenv("XDG_CACHE_HOME", str(cache_home / "different-home"))
        assert cache.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    data = cache_path.read_bytes()
    for private in (b"private-first-id", b"private-second-id", b"private title", b"private-field", b"private payload"):
        assert private not in data

    # Rebuild effective rates in a different order and under a different process-local revision.
    new_catalog = PricingCatalog()
    new_catalog.register("openai", "unused", PricingRates(0.1, 0.1, 0.1))
    new_catalog._entries = {}
    for row in reversed(catalog.entries()):
        new_catalog.add_entry(row)
    assert new_catalog.version != catalog.version
    cache = restart_cache.MonthCache(db_path, new_catalog, new_catalog.version, tz)
    loaded = cache.load(markers)
    assert cache.matches_loaded_candidates
    assert loaded.keys() == entries.keys()
    for key, (session, used_models, sort_key) in loaded.items():
        original = entries[key]
        assert {"title", "metadata"}.isdisjoint(session)
        assert session["id"] == key[1]
        assert session["_usage_bounds"] == original.serialized["_usage_bounds"]
        assert [bound.fold for bound in session["_usage_bounds"]] == [bound.fold for bound in original.serialized["_usage_bounds"]]
        assert all(bound.tzinfo is tz for bound in session["_usage_bounds"])
        assert used_models == original.used_models
        assert sort_key == original.sort_key
        assert {
            name: value for name, value in session.items() if name != "usage_events"
        } == {
            name: value for name, value in original.serialized.items() if name not in {"title", "metadata", "usage_events"}
        }
        for restored, prior in zip(session["usage_events"], original.serialized["usage_events"], strict=True):
            prior = prior.copy()
            if (memo := prior.get("_priced_cost")) is not None:
                prior["_priced_cost"] = (new_catalog, new_catalog.version, *memo[2:])
            assert restored == prior

    first, second = markers
    changed = _make_session("codex", first[1], "new title", "gpt-6-luna",
                            input_tokens=2000, cached_tokens=200, output_tokens=300)
    write_usage_sessions("codex", [changed], db_path=db_path)
    current = {("codex", original): marker for _, original, marker in read_usage_session_markers("codex", db_path=db_path)}
    assert current[first] != markers[first]
    assert cache.load(current).keys() == {second}
    assert not cache.matches_loaded_candidates
    assert cache.load({first: current[first]}) == {}

    cache.save({})
    assert not cache.load(current)
    assert not cache.matches_loaded_candidates
    assert not cache.load({})
    assert cache.matches_loaded_candidates


def test_invalidates_when_identity_pricing_or_timezone_changes(monthly_entries, tmp_path):
    db_path, _, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    cache.save(entries)
    assert restart_cache.MonthCache(db_path, catalog, catalog.version, ZoneInfo("UTC")).load(markers) == {}
    updated_catalog = PricingCatalog(catalog.entries())
    updated_catalog.register("openai", "gpt-6-luna", PricingRates(2, 0.2, 6), aliases=("luna",),
                             off_peak_rates=PricingRates(0.5, 0.05, 1.5))
    assert restart_cache.MonthCache(db_path, updated_catalog, updated_catalog.version, tz).load(markers) == {}

    with closing(sqlite3.connect(db_path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("ALTER TABLE sessions ADD COLUMN future_field TEXT")
        # The unchanged markers still match, even though a schema update is in the WAL.
        assert cache.load(markers) == {}
        assert restart_cache.MonthCache(db_path, catalog, catalog.version, tz).load(markers) == {}

    restart_cache.MonthCache(db_path, catalog, catalog.version, tz).save(entries)
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(db_path.read_bytes())
    replacement.replace(db_path)
    assert restart_cache.MonthCache(db_path, catalog, catalog.version, tz).load(markers) == {}


def test_ignores_invalid_cache_and_publishes_atomically(monthly_entries, monkeypatch):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    cache.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    original = cache_path.read_bytes()
    for invalid in (original[:-1], b"000" + original, original[:-8] + b"\x00bad data"):
        cache_path.write_bytes(invalid)
        assert cache.load(markers) == {}
    cache_path.write_bytes(original)
    cache_path.chmod(0o640)
    assert cache.load(markers) == {}
    cache_path.chmod(0o600)
    with monkeypatch.context() as m:
        m.setattr(restart_cache, "_MAX_CACHE_BYTES", len(original) - 1)
        assert cache.load(markers) == {}

    def failed_replace(source, target):
        assert Path(target) == cache_path
        assert cache_path.read_bytes() == original
        assert stat.S_IMODE(os.stat(source).st_mode) == 0o600
        raise PermissionError("simulated cache publication failure")

    with monkeypatch.context() as m:
        m.setattr(restart_cache.os, "replace", lambda *_: pytest.fail("publication must respect the caller's fence"))
        assert not cache.save(entries, is_current=lambda: False)
    monkeypatch.setattr(restart_cache.os, "replace", failed_replace)
    assert not cache.save(entries)
    assert list(cache_path.parent.iterdir()) == [cache_path]
    assert cache.load(markers).keys() == entries.keys()


def test_only_cache_publication_waits_for_sqlite_recovery(monthly_entries, monkeypatch):
    db_path, _, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    assert cache.save(entries)

    connect = sqlite3.connect
    configured_timeouts = []

    def record_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        configured_timeouts.append(connection.execute("PRAGMA busy_timeout").fetchone()[0])
        return connection

    monkeypatch.setattr(sqlite3, "connect", record_connection)
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    assert cache.load(markers).keys() == markers.keys()
    assert configured_timeouts == [0, 0]

    configured_timeouts.clear()
    assert cache.save(entries)
    assert configured_timeouts == [100, 100]


def test_checksums_do_not_hide_invalid_values_in_matching_rows(monthly_entries):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    cache.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    header, _, body = cache_path.read_bytes().partition(b"\n")
    bad_key = ("codex", "private-first-id")
    matching_hash = hashlib.sha256(json.dumps(bad_key, separators=(",", ":")).encode()).hexdigest().encode()

    for field, bad_value in (
        ("cost_cached_usd", float("nan")), ("savings_usd", float("inf")),
        ("_cost_split_usd", [0, 0, "overflows", 0]), ("total_tokens", "bad"),
        ("cache_hit_rate", True), ("start_time", "last week"),
    ):
        changed_lines = []
        for line in body.splitlines():
            key_hash, _, raw = line.partition(b" ")
            if key_hash == matching_hash:
                marker, session, models = json.loads(raw)
                session[field] = bad_value
                raw = json.dumps([marker, session, models]).encode().replace(b'"overflows"', b"1e999")
            changed_lines.append(key_hash + b" " + raw + b"\n")
        changed = b"".join(changed_lines)
        checksum = hashlib.sha256(changed).hexdigest().encode()
        cache_path.write_bytes(header.rsplit(b" ", 1)[0] + b" " + checksum + b"\n" + changed)
        assert cache.load(markers).keys() == markers.keys() - {bad_key}, field
        assert not cache.matches_loaded_candidates


def _monthly_history(entries, tz):
    now = datetime(2026, 11, 2, tzinfo=tz)
    history = aggregator._aggregate_usage_history(
        [entry.serialized for entry in entries.values()], "all", now,
    )
    data = {key: value for key, value in history.data.items() if key != "sessions"}
    return json.loads(json.dumps({
        "membership": {"start": now.replace(day=1).isoformat(), "end": now.isoformat(), "include_end": True},
        "plausibility": {},
        "data": data,
        "days": history.days,
        "model_days": history.model_days,
        "tool_days": history.tool_days,
    }))


def test_month_history_requires_every_current_priced_entry(monthly_entries):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    history = _monthly_history(entries, tz)
    # Model names and date keys are data, even when they happen to match an internal field name.
    history["model_days"]["title"] = history["model_days"].get("openai|gpt-6-luna", {})
    writer = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    writer.history = history
    assert writer.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    assert b"private" not in cache_path.read_bytes()

    reader = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    assert reader.history is None
    assert reader.load(markers).keys() == markers.keys()
    assert reader.matches_loaded_candidates
    assert reader.history == history

    key = next(iter(markers))
    changed = {**markers, key: ("new marker", *markers[key][1:])}
    for candidates in (changed, {other: marker for other, marker in markers.items() if other != key}):
        assert reader.load(candidates).keys() == markers.keys() - {key}
        assert not reader.matches_loaded_candidates
        assert reader.history is None

    assert writer.save({**entries, key: entries[key]._replace(ctx=())})
    assert reader.load(markers).keys() == markers.keys() - {key}
    assert not reader.matches_loaded_candidates
    assert reader.history is None


def test_unusable_month_history_preserves_valid_prices(monthly_entries, monkeypatch):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    assert cache.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    without_history = cache_path.read_bytes()
    assert cache.load(markers).keys() == markers.keys()
    assert cache.matches_loaded_candidates
    assert cache.history is None

    history = _monthly_history(entries, tz)
    cache.history = {**history, "data": {**history["data"], "sessions": [{"title": "private title"}]}}
    assert cache.save(entries)
    assert b"history " not in cache_path.read_bytes()
    assert b"private title" not in cache_path.read_bytes()

    cache.history = {**history, "data": {**history["data"], "summary": {"title": "private title"}}}
    assert cache.save(entries)
    assert b"history " not in cache_path.read_bytes()
    assert b"private title" not in cache_path.read_bytes()

    cache.history = history
    with monkeypatch.context() as env:
        env.setattr(restart_cache, "_MAX_CACHE_BYTES", len(without_history) + restart_cache._HEADER_BYTES)
        assert cache.save(entries)
        assert cache.load(markers).keys() == markers.keys()
        assert cache.matches_loaded_candidates
        assert cache.history is None

    header, _, body = without_history.partition(b"\n")
    original_history = b"history " + json.dumps(history).encode() + b"\n"
    history["data"]["summary"]["total_tokens"] = "NONFINITE"
    bad_number = b"history " + json.dumps(history).encode() + b"\n"
    for invalid in (
        b"history {\n",
        bad_number.replace(b'"NONFINITE"', b"NaN"),
        bad_number.replace(b'"NONFINITE"', b"1e999"),
        original_history * 2,
    ):
        changed = body + invalid
        checksum = hashlib.sha256(changed).hexdigest().encode()
        cache_path.write_bytes(header.rsplit(b" ", 1)[0] + b" " + checksum + b"\n" + changed)
        assert cache.load(markers).keys() == markers.keys()
        assert cache.matches_loaded_candidates
        assert cache.history is None


@pytest.mark.parametrize("name", ["geteuid", "O_NOFOLLOW", "O_NONBLOCK"])
def test_bypasses_disk_cache_without_posix_privacy_primitives(monthly_entries, monkeypatch, name):
    db_path, cache_home, catalog, tz, markers, entries = monthly_entries
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    cache.save(entries)
    cache_path, = (cache_home / "ai-usage-dashboard").iterdir()
    original = cache_path.read_bytes()

    monkeypatch.delattr(restart_cache.os, name)
    for instance in (cache, restart_cache.MonthCache(db_path, catalog, catalog.version, tz)):
        assert instance.load(markers) == {}
        assert not instance.save({})
    assert cache_path.read_bytes() == original
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600


@pytest.mark.parametrize("source_factory", [antigravity_store_source, claude_store_source])
def test_unpriced_provider_session_restores_optional_fields(monthly_entries, source_factory):
    db_path, _, catalog, tz, _, _ = monthly_entries
    source = source_factory(db_path)
    original = _make_session(source.store_provider, "unpriced", "private title", "unknown-month-cache-model",
                             input_tokens=1000, cached_tokens=200, output_tokens=300)
    original.cost = None
    original.events[0].cost = None
    write_usage_sessions(source.store_provider, [original], db_path=db_path)
    marker_row, = source.extract_session_markers()
    stored_id, original_id, marker = marker_row
    session, = source.extract_sessions_by_ids([stored_id])
    serialized = aggregator._serialize_extracted_session(session)
    assert not serialized["cost_available"]
    key = source.key, original_id
    cache = restart_cache.MonthCache(db_path, catalog, catalog.version, tz)
    assert cache.save({key: aggregator._SessionEntry(
        marker, aggregator._session_entry_context(), serialized,
        frozenset(aggregator._session_used_models(session)), session_sort_key(session),
    )})
    rebuilt, _, _ = cache.load({key: marker})[key]
    assert rebuilt["pricing_status"] == serialized["pricing_status"]
    assert rebuilt["cost_available"] is False
    assert list(rebuilt["usage_events"]) == list(serialized["usage_events"])
