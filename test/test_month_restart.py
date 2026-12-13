"""The month bill reuses priced entries after a process restart."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event

import pytest

from src.parsers import aggregator
from src.usage_store import write_usage_sessions
from test_session_entry_cache import _dated_session

_NOW = datetime.fromisoformat("2026-09-15T12:00:00+00:00")
_DEFERRED = ("comparison", "heatmap", "session_groups")
_PROBE = """
import json
import sys
from datetime import datetime
from src.parsers import aggregator
from src.parsers.store_source import StoreUsageSource

now = datetime.fromisoformat(sys.argv[1])
fetched = []
aggregated = []
read = StoreUsageSource.extract_sessions_by_ids
def record(self, stored_ids):
    fetched.extend(stored_ids)
    return read(self, stored_ids)
StoreUsageSource.extract_sessions_by_ids = record
aggregate = aggregator._aggregate_usage_history
def record_aggregate(*args, **kwargs):
    aggregated.append(True)
    return aggregate(*args, **kwargs)
aggregator._aggregate_usage_history = record_aggregate

bill = aggregator.get_tool_usage(
    "all", time_range="month", include_sessions=False, include_cost_breakdown=True,
    defer=("comparison", "heatmap", "session_groups"), now=now,
)
bill_fetches = sorted(fetched)
bill_aggregations = len(aggregated)
full = aggregator.get_tool_usage("all", time_range="month", now=now) if sys.argv[2] == "full" else {}
print(json.dumps([bill, full, bill_fetches, bill_aggregations]))
"""


def _write(session_id: str, tokens: int = 1_000) -> None:
    session = _dated_session(session_id, "2026-09-10T10:00:00+00:00", tokens=tokens)
    session.title = f"authoritative title for {session_id}"
    write_usage_sessions("codex", [session])


def _request_in_fresh_process(
    *, include_full: bool = True, now: datetime = _NOW,
) -> tuple[dict, dict, list[str], int]:
    result = subprocess.run(
        [sys.executable, "-B", "-c", _PROBE, now.isoformat(), "full" if include_full else "bill"],
        check=True, capture_output=True, text=True, timeout=15,
    )
    bill, full, bill_fetches, bill_aggregations = json.loads(result.stdout)
    return bill, full, bill_fetches, bill_aggregations


def _request_bill() -> dict:
    return aggregator.get_tool_usage(
        "all", time_range="month", include_sessions=False, include_cost_breakdown=True,
        defer=_DEFERRED, now=_NOW,
    )


def _await_writes() -> None:
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=5)


def test_bill_only_restart_does_not_rewrite_matching_priced_cache(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("priced-only")
    probe = _PROBE.replace('defer=("comparison", "heatmap", "session_groups"), now=now,',
                           'defer=("comparison", "heatmap", "session_groups"), now=now, _bill_only=True,')

    def request():
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe, _NOW.isoformat(), "bill"],
            check=True, capture_output=True, text=True, timeout=15,
        )
        return json.loads(result.stdout)

    first = request()
    cache_path, = Path(os.environ["XDG_CACHE_HOME"]).rglob("priced-month.cache")
    original = cache_path.stat()
    second = request()
    assert first[0] == second[0]
    assert second[2] == []
    reused = cache_path.stat()
    assert (reused.st_ino, reused.st_mtime_ns) == (original.st_ino, original.st_mtime_ns)


def test_restarts_only_fetch_sessions_with_changed_markers(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("keep")
    _write("change")
    _write("remove")

    # The first process exits normally after serving the bill, without
    # waiting explicitly for persistence.
    first_bill, _, fetched, aggregations = _request_in_fresh_process(include_full=False)
    assert fetched == ["codex:change", "codex:keep", "codex:remove"]
    assert aggregations == 1
    cache_path, = Path(os.environ["XDG_CACHE_HOME"]).rglob("priced-month.cache")
    original_cache = cache_path.stat()
    next_bill, next_full, fetched, aggregations = _request_in_fresh_process()
    assert fetched == []
    assert aggregations == 0
    assert next_bill == first_bill
    reused_cache = cache_path.stat()
    assert (reused_cache.st_ino, reused_cache.st_mtime_ns) == (original_cache.st_ino, original_cache.st_mtime_ns)
    assert any(
        session["title"] == "authoritative title for keep"
        and session["metadata"]["token_source"] == "reported"
        for session in next_full["sessions"]
    )
    with monkeypatch.context() as cold_environment:
        cold_environment.setenv("XDG_CACHE_HOME", str(cache_path.parent.parent / "fresh-baseline"))
        _, fresh_full, _, fresh_aggregations = _request_in_fresh_process()
    assert fresh_aggregations == 1
    assert next_full == fresh_full

    _write("change", 5_000)
    with closing(sqlite3.connect(os.environ["AI_USAGE_DB_PATH"])) as connection, connection:
        connection.execute("DELETE FROM token_events WHERE session_id = 'codex:remove'")
        connection.execute("DELETE FROM sessions WHERE session_id = 'codex:remove'")
    changed_bill, changed_full, fetched, aggregations = _request_in_fresh_process()
    assert fetched == ["codex:change"]
    assert aggregations == 1
    assert changed_bill["summary"] != first_bill["summary"]
    assert {session["id"] for session in changed_full["sessions"]} == {"keep", "change"}

    # Fresh computation against the same database establishes full payload parity.
    monkeypatch.setenv("XDG_CACHE_HOME", str(Path(os.environ["XDG_CACHE_HOME"]) / "cold"))
    rebuilt_bill, rebuilt_full, fetched, aggregations = _request_in_fresh_process()
    assert fetched == ["codex:change", "codex:keep"]
    assert aggregations == 1
    assert (changed_bill, changed_full) == (rebuilt_bill, rebuilt_full)


def test_rechecks_month_event_boundaries_in_a_fresh_process(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("inside")
    future = _dated_session("future", "2026-09-16T10:00:00+00:00", tokens=5_000)
    write_usage_sessions("codex", [future])

    old_bill, _, _, aggregations = _request_in_fresh_process(include_full=False)
    assert aggregations == 1
    later = datetime.fromisoformat("2026-09-17T12:00:00+00:00")
    new_bill, _, fetched, aggregations = _request_in_fresh_process(include_full=False, now=later)
    assert fetched == []
    assert aggregations == 1
    assert new_bill["summary"]["total_tokens"] > old_bill["summary"]["total_tokens"]

    repeated, _, fetched, aggregations = _request_in_fresh_process(include_full=False, now=later)
    assert (repeated, fetched, aggregations) == (new_bill, [], 0)

    tomorrow = later + timedelta(days=1)
    advanced, _, fetched, aggregations = _request_in_fresh_process(include_full=False, now=tomorrow)
    assert (fetched, aggregations) == ([], 0)
    assert advanced["summary"] == new_bill["summary"]
    assert len(advanced["timeline"]) == len(new_bill["timeline"]) + 1
    assert advanced["analytics"]["monthly_projection_usd"] < new_bill["analytics"]["monthly_projection_usd"]


@pytest.mark.parametrize("damage", ["summary tokens", "model price", "model timing"])
def test_rebuilds_malformed_history_without_refetching_events(monkeypatch, damage) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("inside")
    first, _, _, aggregations = _request_in_fresh_process(include_full=False)
    assert aggregations == 1
    cache_path, = Path(os.environ["XDG_CACHE_HOME"]).rglob("priced-month.cache")
    header, _, body = cache_path.read_bytes().partition(b"\n")
    prices, _, record = body.partition(b"\nhistory ")
    malformed = json.loads(record)
    if damage == "summary tokens":
        malformed["data"]["summary"]["uncached_input"] = "invalid"
    elif damage == "model price":
        malformed["data"]["models"][0]["est_cost_cached_usd"] = "invalid"
    else:
        malformed["data"]["models"][0]["tps"] = "invalid"
    body = prices + b"\nhistory " + json.dumps(malformed).encode() + b"\n"
    prefix = header.rsplit(b" ", 1)[0]
    cache_path.write_bytes(prefix + b" " + hashlib.sha256(body).hexdigest().encode() + b"\n" + body)

    rebuilt, _, fetched, aggregations = _request_in_fresh_process(include_full=False)
    assert (rebuilt, fetched, aggregations) == (first, [], 1)
    restored, _, fetched, aggregations = _request_in_fresh_process(include_full=False)
    assert (restored, fetched, aggregations) == (first, [], 0)


def test_restart_rebuilds_in_place_event_corrections(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("keep")
    _write("change")
    _request_in_fresh_process(include_full=False)

    with closing(sqlite3.connect(os.environ["AI_USAGE_DB_PATH"])) as connection, connection:
        connection.execute(
            "UPDATE token_events SET input_tokens = 5000, total_tokens = 5100 "
            "WHERE session_id = 'codex:change'"
        )

    changed_bill, _, fetched, aggregations = _request_in_fresh_process(include_full=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(Path(os.environ["XDG_CACHE_HOME"]) / "cold"))
    rebuilt_bill, _, _, _ = _request_in_fresh_process(include_full=False)

    assert changed_bill == rebuilt_bill
    assert changed_bill["summary"]["total_tokens"] == 6200
    assert fetched == ["codex:change"]
    assert aggregations == 1


def test_in_process_rebuilds_in_place_wal_corrections(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("change")
    _request_bill()
    _await_writes()
    db_path = Path(os.environ["AI_USAGE_DB_PATH"])

    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute(
            "UPDATE token_events SET input_tokens = 5000, total_tokens = 5100 "
            "WHERE session_id = 'codex:change'"
        )
        connection.commit()
        assert Path(f"{db_path}-wal").stat().st_size > 0
        changed_bill = _request_bill()
        assert changed_bill["summary"]["total_tokens"] == 5100
        _await_writes()
        fresh_bill, _, _, _ = _request_in_fresh_process(include_full=False)
        assert fresh_bill == changed_bill


def test_replacing_database_clears_memory_and_disk_entries(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("replace")
    first = _request_bill()
    _await_writes()
    db_path = Path(os.environ["AI_USAGE_DB_PATH"])
    replacement = tmp_path / "replacement.sqlite"
    with closing(sqlite3.connect(db_path)) as original, closing(sqlite3.connect(replacement)) as copy:
        original.backup(copy)
        copy.execute("UPDATE token_events SET input_tokens = 5000, total_tokens = 5100 WHERE session_id = 'codex:replace'")
        copy.commit()
    replacement.replace(db_path)

    second = _request_bill()
    assert second["summary"] != first["summary"]
    fresh, _, _, _ = _request_in_fresh_process()
    assert second == fresh


def test_write_during_month_build_skips_obsolete_cache_publication(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("change")

    real_fetch = aggregator._fetch_stale_sessions
    wrote = Event()

    def write_after_read(source, targets):
        result = real_fetch(source, targets)
        if not wrote.is_set():
            _write("change", 5_000)
            wrote.set()
        return result

    monkeypatch.setattr(aggregator, "_fetch_stale_sessions", write_after_read)
    _request_bill()
    assert wrote.is_set()

    # Wait for any scheduled writer and verify a follow-up build reads the new row.
    _await_writes()
    assert not list(Path(os.environ["XDG_CACHE_HOME"]).rglob("*"))
    assert _request_bill()["summary"]["total_tokens"] == 5_100


def test_a_skipped_background_write_can_save_on_the_next_rebuild(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("keep")
    real_save = aggregator.MonthCache.save
    calls: list[bool] = []

    def write_during_save(cache, entries, *, is_current):
        if not calls:
            older = _dated_session("before-month", "2026-07-20T10:00:00+00:00")
            write_usage_sessions("codex", [older])
        saved = real_save(cache, entries, is_current=is_current)
        calls.append(saved)
        return saved

    monkeypatch.setattr(aggregator.MonthCache, "save", write_during_save)
    first = _request_bill()
    _await_writes()
    assert calls == [False]

    second = _request_bill()
    _await_writes()
    assert second["summary"] == first["summary"]
    assert calls == [False, True]
    assert _request_in_fresh_process(include_full=False)[2] == []


def test_coalesces_consecutive_rebuilds_while_a_write_is_running(monkeypatch) -> None:
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _write("change")
    real_save = aggregator.MonthCache.save
    writing, release = Event(), Event()
    attempts: list[tuple[int, bool]] = []

    def pause_first_save(cache, entries, *, is_current):
        if not attempts:
            writing.set()
            assert release.wait(timeout=5)
        count = entries[("codex", "change")].serialized["total_tokens"]
        saved = real_save(cache, entries, is_current=is_current)
        attempts.append((count, saved))
        return saved

    monkeypatch.setattr(aggregator.MonthCache, "save", pause_first_save)
    try:
        _request_bill()
        assert writing.wait(timeout=5)
        _write("change", 3_000)
        _request_bill()
        _write("change", 5_000)
        newest = _request_bill()
    finally:
        release.set()
        _await_writes()

    assert attempts == [(1_100, False), (5_100, True)]
    restored, _, fetched, aggregations = _request_in_fresh_process(include_full=False)
    assert fetched == []
    assert aggregations == 0
    assert restored == newest
