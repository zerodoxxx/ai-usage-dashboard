"""T3-managed Antigravity usage import regressions."""
from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.app as app_module
from src import t3_agy_usage as capture
from src.agy_conversation_usage import AgyCall, read_conversation_calls
from src.agy_usage import build_recorded_session
from src.usage_store import read_usage_sessions, write_usage_sessions
from test_store_read_path import TestClient, _get_revalidated_usage
from tests_agy_support import (
    PLANNER,
    create_conversation_db,
    duration_message,
    field_bytes,
    gen_row,
    open_live_wal_writer,
    planner_metadata,
    usage_message,
    write_conversation,
)


def _profile(state_dir: Path, account: str, conversation_id: str) -> Path:
    path = state_dir / "providers" / "antigravity" / account / "antigravity-acp" / "conversations" / f"{conversation_id}.db"
    path.parent.mkdir(parents=True)
    return path


def _sessions(db_path: Path):
    return read_usage_sessions("antigravity", db_path=db_path)


def test_sync_imports_all_profiles_and_replays_by_native_id(tmp_path):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    first = _profile(state_dir, "account-a", "conversation-a")
    second = _profile(state_dir, "account-b", "conversation-b")
    write_conversation(first.parents[1], "conversation-a", [
        {"uncached": 100, "cache_read": 20, "output": 30, "model": "gemini-3.8-flash"},
    ])
    write_conversation(second.parents[1], "conversation-b", [
        {"uncached": 40, "cache_read": 10, "output": 12, "model": "gemini-3.8-flash"},
    ])

    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 2
    assert importer.sync() == 0
    sessions = _sessions(db_path)
    assert {session.id for session in sessions} == {"conversation-a", "conversation-b"}
    assert sum(session.usage.total_tokens for session in sessions) == 212
    assert all(session.metadata["token_origin"] == "agy-conversation-db" for session in sessions)
    assert all(session.metadata["estimated"] is False for session in sessions)


def test_replay_adds_speed_to_existing_antigravity_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation")
    start = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    call_time = int(start.timestamp())
    timing = field_bytes(11, duration_message(seconds=2, nanos=250_000_000)) + field_bytes(
        12, duration_message(seconds=1, nanos=750_000_000),
    )
    model_id = "gemini-3.8-flash"
    create_conversation_db(path, [
        (0, gen_row(usage_message(output=240, reasoning=200), model=model_id, steps=[1], timing=timing)),
        (1, gen_row(usage_message(output=100), model=model_id, steps=[2])),
        (2, gen_row(usage_message(output=600), model=model_id, steps=[3], timing=timing)),
    ], [
        (1, PLANNER, planner_metadata(call_time)),
        (2, PLANNER, planner_metadata(call_time + 120)),
        (3, PLANNER, planner_metadata(call_time + 86400)),
    ])
    calls = read_conversation_calls(path)
    assert calls is not None
    old_snapshot = build_recorded_session(path.stem, [replace(call, duration_seconds=None) for call in calls])
    assert write_usage_sessions("antigravity", [old_snapshot], db_path=db_path) == 1

    query = "/api/usage?tool=agy&time_range=custom&start=2026-11-01&end=2026-11-01"
    with TestClient(app_module.app) as client:
        before = client.get(query)
        assert before.status_code == 200
        assert before.json()["models"][0]["tps_status"] == "unavailable"
        importer = capture.T3AntigravityCapture(state_dir, db_path)
        assert importer.sync() == 1
        assert importer.sync() == 0
        response = _get_revalidated_usage(client, query, monkeypatch)

    assert response.status_code == 200
    (model,) = response.json()["models"]
    assert model["call_count"] == 2 and model["output"] == 340
    assert model["tps_calls"] == 1 and model["tps_output_tokens"] == 240
    assert model["tps_duration_seconds"] == 4
    assert model["tps"] == 60 and model["tps_status"] == "approximate"


def test_recorded_session_exposes_ttft_only_for_timed_calls():
    start = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    timed = AgyCall(
        step_index=1, gen_index=0, timestamp=start, model="gemini-3.8-flash",
        uncached_input=10, cache_read=0, output=40, reasoning=0, ttft_seconds=0.8,
    )
    untimed = AgyCall(
        step_index=2, gen_index=1, timestamp=start, model="gemini-3.8-flash",
        uncached_input=10, cache_read=0, output=40, reasoning=0,
    )

    session = build_recorded_session("conversation", [timed, untimed])

    assert session.events[0].metadata["ttft_seconds"] == 0.8
    assert session.events[0].metadata["ttft_kind"] == "recorded"
    assert "ttft_seconds" not in session.events[1].metadata
    assert "ttft_kind" not in session.events[1].metadata


def test_default_state_dir_uses_t3code_home(tmp_path, monkeypatch):
    t3_home = tmp_path / "custom-t3-home"
    state_dir = t3_home / "userdata"
    path = _profile(state_dir, "account", "conversation")
    write_conversation(path.parents[1], "conversation", [
        {"uncached": 2, "output": 3, "model": "gemini-3.8-flash"},
    ])
    monkeypatch.setenv("T3CODE_HOME", str(t3_home))
    importer = capture.T3AntigravityCapture(db_path=tmp_path / "usage.db")
    assert importer.t3_state_dir == state_dir
    assert importer.sync() == 1


def test_no_source_files_does_not_create_usage_database(tmp_path):
    db_path = tmp_path / "not-created" / "usage.db"
    importer = capture.T3AntigravityCapture(tmp_path / "missing-userdata", db_path)
    assert importer.sync() == 0
    assert not db_path.exists()


def test_restart_reuses_checkpoint_for_undated_conversation(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation-undated")
    create_conversation_db(path, [
        (0, gen_row(usage_message(uncached=10, output=2), model="gemini-3.8-flash")),
    ])
    stamp = 1_800_000_000
    os.utime(path, (stamp, stamp))

    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 1
    (session,) = _sessions(db_path)
    assert session.start_time == datetime.fromtimestamp(stamp, tz=timezone.utc)
    assert session.events[0].timestamp is None

    def unexpected_read(_path):
        pytest.fail("An unchanged conversation was decoded again")

    monkeypatch.setattr(capture, "read_conversation_calls", unexpected_read)
    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 0


def test_replay_and_decoder_changes_reimport_existing_checkpoints(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation")
    write_conversation(path.parents[1], path.stem, [{"uncached": 10, "output": 2}])

    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 1
    assert capture.T3AntigravityCapture(state_dir, db_path, replay=True).sync() == 1
    monkeypatch.setattr(capture, "_CAPTURE_VERSION", capture._CAPTURE_VERSION + 1)
    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 1
    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 0


def test_store_removal_invalidates_process_local_checkpoints(tmp_path):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation")
    write_conversation(path.parents[1], path.stem, [{"uncached": 10, "output": 2}])
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 1
    assert importer.sync() == 0

    db_path.rename(tmp_path / "moved.db")

    assert importer.sync() == 1
    assert _sessions(db_path)[0].usage.total_tokens == 12


def test_title_only_update_reimports_only_that_conversation(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    first = _profile(state_dir, "account", "first")
    second = first.with_name("second.db")
    calls = [{"uncached": 10, "output": 2}]
    write_conversation(first.parents[1], first.stem, calls)
    write_conversation(second.parents[1], second.stem, calls)
    summary = first.parents[1] / "conversation_summaries.db"
    with closing(sqlite3.connect(summary)) as connection, connection:
        connection.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)"
        )
        connection.execute("INSERT INTO conversation_summaries VALUES ('first', 'Old title', NULL)")
        connection.execute("INSERT INTO conversation_summaries VALUES ('second', 'Other title', NULL)")

    assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 2
    resolved = []

    def track_reads(path):
        resolved.append(path)
        return read_conversation_calls(path)

    monkeypatch.setattr(capture, "read_conversation_calls", track_reads)
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 0
    for title in ("New title", "Old title"):
        with closing(sqlite3.connect(summary)) as connection, connection:
            connection.execute("UPDATE conversation_summaries SET title = ? WHERE conversation_id = 'first'", (title,))
        assert importer.sync() == 1
        assert {session.id: session.title for session in _sessions(db_path)} == {
            "first": title, "second": "Other title",
        }
    assert resolved == [first, first]


def test_wal_only_change_is_imported(tmp_path):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    conversation_id = "conversation-wal"
    path = _profile(state_dir, "account", conversation_id)
    create_conversation_db(path, [
        (0, gen_row(usage_message(uncached=10, output=2), model="gemini-3.8-flash", steps=[1])),
    ], [(1, PLANNER, planner_metadata(1_800_000_000))], wal=True)
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 1
    initial_main_stat = path.stat()

    with closing(open_live_wal_writer(path, [
        (1, gen_row(usage_message(uncached=30, output=5), model="gemini-3.8-flash", steps=[3])),
    ], [(3, PLANNER, planner_metadata(1_800_000_060))])):
        assert path.stat().st_mtime_ns == initial_main_stat.st_mtime_ns
        assert Path(f"{path}-wal").stat().st_size > 0
        assert capture.T3AntigravityCapture(state_dir, db_path).sync() == 1
        session = _sessions(db_path)[0]
        assert session.call_count == 2
        assert session.usage.total_tokens == 47


def test_unreadable_conversation_retries_after_backoff(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation-retry")
    write_conversation(path.parents[1], "conversation-retry", [
        {"uncached": 10, "output": 2, "model": "gemini-3.8-flash"},
    ])
    real_reader = capture.read_conversation_calls
    now = capture.monotonic()
    monkeypatch.setattr(capture, "monotonic", lambda: now)
    monkeypatch.setattr(capture, "read_conversation_calls", lambda _path: None)
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 0
    assert not db_path.exists()
    monkeypatch.setattr(capture, "read_conversation_calls", real_reader)
    assert importer.next_sync_delay_seconds == 60
    assert importer.sync() == 0
    now += 60
    assert importer.sync() == 1
    assert importer.next_sync_delay_seconds == 30


def test_store_failure_retries_without_marking_revision_captured(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation-store-retry")
    write_conversation(path.parents[1], "conversation-store-retry", [
        {"uncached": 10, "output": 2, "model": "gemini-3.8-flash"},
    ])
    real_write = capture.write_usage_sessions
    writes = 0

    def fail_once(*args, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(capture, "write_usage_sessions", fail_once)
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    with pytest.raises(sqlite3.OperationalError):
        importer.sync()
    assert importer.sync() == 1
    assert _sessions(db_path)[0].usage.total_tokens == 12


def test_empty_readable_database_is_cached_without_creating_store(tmp_path):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    path = _profile(state_dir, "account", "conversation-empty")
    create_conversation_db(path)
    assert read_conversation_calls(path) == []
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 0
    assert importer.sync() == 0
    assert importer.next_sync_delay_seconds == 60
    assert not db_path.exists()


def test_failing_conversation_is_skipped_and_retried_without_blocking_others(tmp_path, monkeypatch):
    state_dir = tmp_path / "userdata"
    db_path = tmp_path / "usage.db"
    broken = _profile(state_dir, "account-a", "conversation-broken")
    healthy = _profile(state_dir, "account-b", "conversation-healthy")
    write_conversation(broken.parents[1], "conversation-broken", [
        {"uncached": 10, "output": 2, "model": "gemini-3.8-flash"},
    ])
    write_conversation(healthy.parents[1], "conversation-healthy", [
        {"uncached": 40, "output": 12, "model": "gemini-3.8-flash"},
    ])
    real_reader = capture.read_conversation_calls

    def fail_for_broken(path):
        if path == broken:
            raise ValueError("unexpected schema")
        return real_reader(path)

    monkeypatch.setattr(capture, "read_conversation_calls", fail_for_broken)
    importer = capture.T3AntigravityCapture(state_dir, db_path)
    assert importer.sync() == 1
    assert [session.id for session in _sessions(db_path)] == ["conversation-healthy"]

    monkeypatch.setattr(capture, "read_conversation_calls", real_reader)
    # A changed source revision may be retried immediately.
    write_conversation(broken.parents[1], broken.stem, [{"uncached": 20, "output": 2}])
    assert importer.sync() == 1
    assert {session.id for session in _sessions(db_path)} == {"conversation-broken", "conversation-healthy"}


def test_t3_agy_sync_loop_keeps_running_after_unexpected_error():
    class FlakyCapture:
        next_sync_delay_seconds = 0.01

        def __init__(self, loop, stop):
            self.loop = loop
            self.stop = stop
            self.calls = 0

        def sync(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("unexpected failure")
            self.loop.call_soon_threadsafe(self.stop.set)
            return 0

    async def run() -> int:
        stop = asyncio.Event()
        fake = FlakyCapture(asyncio.get_running_loop(), stop)
        await asyncio.wait_for(app_module._sync_t3_agy(fake, stop), timeout=5)
        return fake.calls

    assert asyncio.run(run()) == 2
