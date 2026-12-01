"""read_session_title tests against synthetic conversation_summaries databases."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from src.agy_usage import read_session_title


def _summaries_db(path: Path, rows=()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)"
        )
        connection.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?)", rows)
        connection.commit()
    finally:
        connection.close()
    return path


def test_returns_stored_title(tmp_path):
    db = _summaries_db(tmp_path / "conversation_summaries.db", [("conv-1", "Plan the release", None)])

    assert read_session_title(db, "conv-1") == "Plan the release"


def test_reads_database_whose_path_contains_a_space(tmp_path):
    db = _summaries_db(tmp_path / "agy data" / "conversation_summaries.db", [("conv-2", "Fix login", None)])

    assert read_session_title(db, "conv-2") == "Fix login"


def test_reads_committed_title_while_wal_writer_stays_open(tmp_path):
    db = tmp_path / "conversation_summaries.db"
    _summaries_db(db)
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", ("conv-3", "Live title", None))
        writer.commit()

        assert read_session_title(db, "conv-3") == "Live title"
    finally:
        writer.close()


def test_waits_for_writer_commit_instead_of_reading_pre_commit_state(tmp_path):
    db = _summaries_db(tmp_path / "conversation_summaries.db", [("conv-4", "Old title", None)])
    writer = sqlite3.connect(db)
    result = {}
    try:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute(
            "UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?", ("Fresh title", "conv-4"),
        )
        reader = threading.Thread(target=lambda: result.update(title=read_session_title(db, "conv-4")))
        reader.start()
        time.sleep(0.5)
        writer.commit()
    finally:
        writer.close()
    reader.join(timeout=10)

    assert result.get("title") == "Fresh title"


def test_missing_database_returns_none(tmp_path):
    assert read_session_title(tmp_path / "absent" / "conversation_summaries.db", "conv-5") is None
