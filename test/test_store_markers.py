"""Change markers and subset reads used by the incremental session cache."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import read_usage_session_markers, read_usage_sessions, write_usage_sessions


def _make_session(session_id: str, *, events: int, days_ago: int) -> UsageSession:
    timestamp = datetime(2026, 1, 15, tzinfo=timezone.utc) - timedelta(days=days_ago)
    usage = TokenUsage(input_tokens=10, cached_input_tokens=0, output_tokens=5, total_tokens=15)
    cost = CostEstimate(
        cached_usd=0.01, uncached_usd=0.02, savings_usd=0.01, reported_usd=None, source="estimated",
    )
    event_list = [
        UsageEvent(
            timestamp=timestamp + timedelta(seconds=index),
            model="gpt-test",
            usage=usage,
            cost=cost,
            event_id=f"{session_id}-event-{index}",
        )
        for index in range(events)
    ]
    return UsageSession(
        id=session_id,
        tool="codex",
        provider="codex",
        model="gpt-test",
        title=session_id,
        created_at=timestamp,
        start_time=timestamp,
        end_time=timestamp,
        activity_at=timestamp,
        usage=usage,
        events=event_list,
        cost=cost,
        metadata={"estimated": False, "token_source": "reported"},
        call_count=events,
    )


def _markers_by_original_id(db: Path) -> dict[str, tuple]:
    markers = read_usage_session_markers("codex", db_path=db)
    assert markers is not None
    return {original: marker for _, original, marker in markers}


def test_markers_follow_read_order_and_count_events(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    write_usage_sessions(
        "codex",
        [_make_session("sess-new", events=3, days_ago=1), _make_session("sess-old", events=1, days_ago=5)],
        db,
    )

    markers = read_usage_session_markers("codex", db_path=db)
    sessions = read_usage_sessions("codex", db)

    assert markers is not None
    assert [session.id for session in sessions] == ["sess-old", "sess-new"]
    assert [original for _, original, _ in markers] == [session.id for session in sessions]
    assert [marker[1] for _, _, marker in markers] == [1, 3]


def test_rewriting_one_session_changes_only_its_marker(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    write_usage_sessions(
        "codex",
        [_make_session("sess-new", events=3, days_ago=1), _make_session("sess-old", events=1, days_ago=5)],
        db,
    )
    before = _markers_by_original_id(db)

    write_usage_sessions("codex", [_make_session("sess-old", events=1, days_ago=5)], db)
    after = _markers_by_original_id(db)

    assert after["sess-old"] != before["sess-old"]
    assert after["sess-new"] == before["sess-new"]


def test_deleting_a_middle_event_changes_marker_without_changing_max_id(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    write_usage_sessions("codex", [_make_session("session", events=3, days_ago=1)], db)
    before = _markers_by_original_id(db)["session"]

    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "DELETE FROM token_events WHERE session_id = ? AND step_index = ?",
            ("codex:session", 1),
        )

    after = _markers_by_original_id(db)["session"]
    assert after == (before[0], 2, before[2])


def test_session_ids_subset_matches_full_read(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    write_usage_sessions(
        "codex",
        [_make_session("sess-new", events=3, days_ago=1), _make_session("sess-old", events=1, days_ago=5)],
        db,
    )
    markers = read_usage_session_markers("codex", db_path=db)
    assert markers is not None
    stored_id = next(stored for stored, original, _ in markers if original == "sess-new")

    subset = read_usage_sessions("codex", db, session_ids=[stored_id])
    full = [session for session in read_usage_sessions("codex", db) if session.id == "sess-new"]

    assert [session.to_legacy_dict(include_events=True) for session in subset] == [
        session.to_legacy_dict(include_events=True) for session in full
    ]
    assert read_usage_sessions("codex", db, session_ids=[]) == []


def test_missing_database_returns_none_markers(tmp_path: Path) -> None:
    assert read_usage_session_markers("codex", db_path=tmp_path / "absent" / "usage.db") is None
