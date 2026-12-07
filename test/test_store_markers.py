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


def _seed_old_session(db: Path, session_id: str = "old-sess") -> str:
    old_ts = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    usage = TokenUsage(input_tokens=10, cached_input_tokens=0, output_tokens=5, total_tokens=15)
    cost = CostEstimate(
        cached_usd=0.01, uncached_usd=0.02, savings_usd=0.01, reported_usd=None, source="estimated",
    )
    session = UsageSession(
        id=session_id,
        tool="codex",
        provider="codex",
        model="gpt-test",
        title=session_id,
        created_at=old_ts,
        start_time=old_ts,
        end_time=old_ts,
        activity_at=old_ts,
        usage=usage,
        events=[UsageEvent(timestamp=old_ts, model="gpt-test", usage=usage, cost=cost, event_id=f"{session_id}-ev-0")],
        cost=cost,
        metadata={"estimated": False, "token_source": "reported"},
        call_count=1,
    )
    write_usage_sessions("codex", [session], db)
    return f"codex:{session_id}"


_BOUND = ("2026-09-01T00:00:00+00:00", "2026-09-01")


def _recent_map(db: Path) -> dict[str, bool]:
    markers = read_usage_session_markers("codex", db_path=db, recent_since=_BOUND)
    assert markers is not None
    return {original: recent for _, original, _, recent in markers}


def test_recent_since_none_preserves_three_tuple_output(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    _seed_old_session(db, "old-a")
    markers = read_usage_session_markers("codex", db_path=db, recent_since=None)
    assert markers is not None
    assert len(markers) == 1
    assert len(markers[0]) == 3


def test_old_session_is_excluded_from_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    _seed_old_session(db, "old-a")
    assert _recent_map(db) == {"old-a": False}


def test_session_recent_only_by_updated_at_is_excluded(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    stored_id = _seed_old_session(db, "old-updated")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            ("2026-10-15T12:00:00+00:00", stored_id),
        )
    assert _recent_map(db) == {"old-updated": False}


def test_event_timestamp_at_or_after_bound_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    stored_id = _seed_old_session(db, "ev-recent")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE token_events SET timestamp = ? WHERE session_id = ?",
            ("2026-09-01T00:00:00+00:00", stored_id),
        )
    assert _recent_map(db) == {"ev-recent": True}


def test_session_with_events_straddling_bound_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    # One event after the bound; the other event and every session time column stay old.
    late = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    old = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    usage = TokenUsage(input_tokens=10, cached_input_tokens=0, output_tokens=5, total_tokens=15)
    cost = CostEstimate(cached_usd=0.01, uncached_usd=0.02, savings_usd=0.01, reported_usd=None, source="estimated")
    write_usage_sessions("codex", [UsageSession(
        id="straddle", tool="codex", provider="codex", model="gpt-test", title="straddle",
        created_at=old, start_time=old, end_time=old, activity_at=old, usage=usage, cost=cost,
        events=[
            UsageEvent(timestamp=old, model="gpt-test", usage=usage, cost=cost, event_id="straddle-ev-0"),
            UsageEvent(timestamp=late, model="gpt-test", usage=usage, cost=cost, event_id="straddle-ev-1"),
        ],
        metadata={"estimated": False, "token_source": "reported"}, call_count=2,
    )], db)
    assert _recent_map(db) == {"straddle": True}


def test_event_timestamp_missing_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    stored_id = _seed_old_session(db, "ev-missing")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE token_events SET timestamp_missing = 1 WHERE session_id = ?",
            (stored_id,),
        )
    assert _recent_map(db) == {"ev-missing": True}


def _seed_nullable_old_session(
    db: Path,
    session_id: str,
    *,
    session_timestamp: str | None = "2025-06-15T12:00:00+00:00",
    session_date: str | None = "2025-06-15",
    created_at: str | None = "2025-06-15T12:00:00+00:00",
    start_time: str | None = "2025-06-15T12:00:00+00:00",
    end_time: str | None = "2025-06-15T12:00:00+00:00",
    activity_at: str | None = "2025-06-15T12:00:00+00:00",
    event_timestamp: str | None = "2025-06-15T12:00:00+00:00",
    timestamp_missing: int = 0,
) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE sessions ("
            "session_id TEXT PRIMARY KEY, provider TEXT NOT NULL, timestamp TEXT, date TEXT, "
            "created_at TEXT, start_time TEXT, end_time TEXT, activity_at TEXT, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE token_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, session_id TEXT NOT NULL, "
            "timestamp TEXT, timestamp_missing INTEGER NOT NULL DEFAULT 0)"
        )
        stored_id = f"codex:{session_id}"
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stored_id, "codex", session_timestamp, session_date,
                created_at, start_time, end_time, activity_at, "2025-06-15T12:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO token_events (provider, session_id, timestamp, timestamp_missing) VALUES (?, ?, ?, ?)",
            ("codex", stored_id, event_timestamp, timestamp_missing),
        )


def test_event_null_timestamp_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    _seed_nullable_old_session(db, "ev-null", event_timestamp=None)
    assert _recent_map(db) == {"ev-null": True}


def test_event_non_canonical_timestamp_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    stored_id = _seed_old_session(db, "ev-noncanon")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE token_events SET timestamp = ? WHERE session_id = ?",
            ("2025-06-15T12:00:00+05:30", stored_id),
        )
    assert _recent_map(db) == {"ev-noncanon": True}


def test_event_pre_2020_timestamp_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    stored_id = _seed_old_session(db, "ev-1999")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE token_events SET timestamp = ? WHERE session_id = ?",
            ("2019-12-31T23:59:59+00:00", stored_id),
        )
    assert _recent_map(db) == {"ev-1999": True}


def test_each_session_time_column_recent_or_non_canonical_marks_recent(tmp_path: Path) -> None:
    for col in ("timestamp", "created_at", "start_time", "end_time", "activity_at"):
        db = tmp_path / f"{col}.db"
        stored_id = _seed_old_session(db, f"sess-{col}")
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute(
                f"UPDATE sessions SET {col} = ? WHERE session_id = ?",
                ("2026-09-01T00:00:00+00:00", stored_id),
            )
        assert _recent_map(db) == {f"sess-{col}": True}

        db_nc = tmp_path / f"{col}-nc.db"
        stored_id_nc = _seed_old_session(db_nc, f"sess-{col}-nc")
        with closing(sqlite3.connect(db_nc)) as connection, connection:
            connection.execute(
                f"UPDATE sessions SET {col} = ? WHERE session_id = ?",
                ("2025-06-15T12:00:00Z", stored_id_nc),
            )
        assert _recent_map(db_nc) == {f"sess-{col}-nc": True}


def test_all_session_time_columns_null_marks_recent(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    _seed_nullable_old_session(
        db,
        "all-null",
        session_timestamp=None,
        created_at=None,
        start_time=None,
        end_time=None,
        activity_at=None,
    )
    assert _recent_map(db) == {"all-null": True}


def test_session_date_recent_null_or_non_iso_marks_recent(tmp_path: Path) -> None:
    for idx, bad_date in enumerate(("2026-09-01", None, "2025-6-15", "unknown")):
        db = tmp_path / f"date-{idx}.db"
        _seed_nullable_old_session(db, "date-sess", session_date=bad_date)
        assert _recent_map(db) == {"date-sess": True}


def test_recent_since_works_without_optional_session_columns(tmp_path: Path) -> None:
    db = tmp_path / "minimal.db"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE sessions ("
            "session_id TEXT PRIMARY KEY, provider TEXT NOT NULL, timestamp TEXT, "
            "date TEXT, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE token_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, "
            "session_id TEXT NOT NULL, timestamp TEXT)"
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
            ("codex:old-min", "codex", "2025-01-01T00:00:00+00:00", "2025-01-01", "2025-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO token_events (provider, session_id, timestamp) VALUES (?, ?, ?)",
            ("codex", "codex:old-min", "2025-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
            ("codex:new-min", "codex", "2026-09-10T00:00:00+00:00", "2026-09-10", "2026-10-01T00:00:00+00:00"),
        )
    assert _recent_map(db) == {"old-min": False, "new-min": True}


def test_updated_at_is_recency_column_only_when_end_time_column_is_missing(tmp_path: Path) -> None:
    def seed(db: Path, *, with_end_time: bool) -> None:
        end_column = "end_time TEXT, " if with_end_time else ""
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute(
                "CREATE TABLE sessions ("
                "session_id TEXT PRIMARY KEY, provider TEXT NOT NULL, timestamp TEXT, "
                f"date TEXT, {end_column}updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE token_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, "
                "session_id TEXT NOT NULL, timestamp TEXT)"
            )
            values = ("codex:s", "codex", "2025-01-01T00:00:00+00:00", "2025-01-01")
            if with_end_time:
                values += ("2025-01-01T00:00:00+00:00",)
            connection.execute(
                f"INSERT INTO sessions VALUES ({', '.join('?' * (len(values) + 1))})",
                (*values, "2026-10-01T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO token_events (provider, session_id, timestamp) VALUES (?, ?, ?)",
                ("codex", "codex:s", "2025-01-01T00:00:00+00:00"),
            )

    legacy = tmp_path / "legacy.db"
    seed(legacy, with_end_time=False)
    assert _recent_map(legacy) == {"s": True}

    normal = tmp_path / "normal.db"
    seed(normal, with_end_time=True)
    assert _recent_map(normal) == {"s": False}
