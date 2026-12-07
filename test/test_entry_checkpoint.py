"""Tests for the disposable SQLite entry checkpoint sidecar."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.entry_checkpoint as entry_checkpoint
import src.parsers.aggregator as aggregator
from src.entry_checkpoint import (
    EntryCheckpoint,
    checkpoint_enabled,
    db_identity_for,
    default_checkpoint_path,
)
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_serialized(session_id: str = "s1", model: str = "gpt-6-luna") -> tuple[dict, frozenset, str]:
    t0 = datetime(2026, 9, 16, 1, 0, tzinfo=timezone.utc)
    session = UsageSession(
        id=session_id,
        tool="codex",
        provider="codex",
        model=model,
        title=f"Session {session_id}",
        created_at=t0,
        usage=TokenUsage(input_tokens=1_000, cached_input_tokens=200, output_tokens=300),
        events=[
            UsageEvent(
                event_id=f"{session_id}-ev1",
                timestamp=t0,
                model=model,
                usage=TokenUsage(input_tokens=1_000, cached_input_tokens=200, output_tokens=300),
            ),
        ],
        call_count=1,
    )
    serialized = aggregator._serialize_extracted_session(session)
    used_models = frozenset({("codex", model)})
    sort_key = t0.isoformat()
    return serialized, used_models, sort_key


def test_env_helpers_and_db_identity(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_USAGE_ENTRY_CHECKPOINT", raising=False)
    assert checkpoint_enabled() is False

    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "0")
    assert checkpoint_enabled() is False

    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "1")
    assert checkpoint_enabled() is True

    monkeypatch.delenv("AI_USAGE_ENTRY_CHECKPOINT_PATH", raising=False)
    default_path = default_checkpoint_path()
    assert default_path == Path.home() / "Library" / "Caches" / "ai-usage" / "entry-checkpoint.sqlite3"

    override = tmp_path / "custom" / "cp.sqlite3"
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT_PATH", str(override))
    assert default_checkpoint_path() == override

    missing_ident = db_identity_for(tmp_path / "missing.db")
    assert missing_ident[1:] == (0, 0)

    real_db = tmp_path / "usage.db"
    real_db.write_bytes(b"abc")
    ident = db_identity_for(real_db)
    st = real_db.resolve().stat()
    assert ident == (str(real_db.resolve()), st.st_dev, st.st_ino)


def test_publish_load_round_trip_and_filtering(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "entry-checkpoint.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 100)
    cp = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="code-v1")

    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    k1 = ("codex", "s1")
    k2 = ("codex", "s2")
    marker1 = ("2026-09-16T01:00:00+00:00", 1, 10)
    marker2 = ("2026-09-16T02:00:00+00:00", 2, 20)

    ok = cp.publish(
        {
            k1: (marker1, "UTC", "fp1", s1, m1, sk1),
            k2: (marker2, "UTC", "fp1", s2, m2, sk2),
        },
        live_keys={"codex": {"s1", "s2"}},
    )
    assert ok is True

    loaded = cp.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="UTC", pricing_fp="fp1")
    assert set(loaded.keys()) == {k1, k2}
    assert loaded[k1][1] == m1 and loaded[k1][2] == sk1
    assert aggregator._build_usage_data([loaded[k1][0]], "all") == aggregator._build_usage_data([s1], "all")

    # Marker mismatch excludes k1, keeps k2
    loaded_marker = cp.load(
        [k1, k2],
        markers={k1: ("2026-09-16T01:00:00+00:00", 99, 10), k2: marker2},
        tz="UTC",
        pricing_fp="fp1",
    )
    assert set(loaded_marker.keys()) == {k2}

    # tz mismatch excludes all
    assert cp.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="America/New_York", pricing_fp="fp1") == {}

    # pricing_fp mismatch excludes all
    assert cp.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="UTC", pricing_fp="fp2") == {}


def test_corrupt_row_is_skipped_without_affecting_other_rows(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 100)
    cp = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="code-v1")

    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    k1, k2 = ("codex", "s1"), ("codex", "s2")
    marker1, marker2 = ("t1", 1, 1), ("t2", 1, 2)
    assert cp.publish(
        {
            k1: (marker1, "UTC", "fp1", s1, m1, sk1),
            k2: (marker2, "UTC", "fp1", s2, m2, sk2),
        },
        live_keys={"codex": {"s1", "s2"}},
    )

    conn = sqlite3.connect(cp_path)
    conn.execute("UPDATE entries SET doc = '{broken-json' WHERE original_id = 's1'")
    conn.commit()
    conn.close()

    loaded = cp.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="UTC", pricing_fp="fp1")
    assert set(loaded.keys()) == {k2}


def test_meta_mismatch_ignored_then_rebuilt_on_publish(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id_1 = (str(tmp_path / "usage.db"), 1, 100)
    db_id_2 = (str(tmp_path / "usage.db"), 1, 200)

    cp1 = EntryCheckpoint(cp_path, db_identity=db_id_1, code_fingerprint="code-v1")
    s1, m1, sk1 = _make_serialized("s1")
    k1 = ("codex", "s1")
    marker1 = ("t1", 1, 1)
    assert cp1.publish({k1: (marker1, "UTC", "fp1", s1, m1, sk1)}, live_keys={"codex": {"s1"}})

    # Code fingerprint mismatch -> ignored on load
    cp_code = EntryCheckpoint(cp_path, db_identity=db_id_1, code_fingerprint="code-v2")
    assert cp_code.load([k1], markers={k1: marker1}, tz="UTC", pricing_fp="fp1") == {}

    # DB identity mismatch -> ignored on load
    cp_db = EntryCheckpoint(cp_path, db_identity=db_id_2, code_fingerprint="code-v1")
    assert cp_db.load([k1], markers={k1: marker1}, tz="UTC", pricing_fp="fp1") == {}

    # Format version mismatch -> ignored on load
    conn = sqlite3.connect(cp_path)
    conn.execute("UPDATE meta SET format_version = 999")
    conn.commit()
    conn.close()
    assert cp1.load([k1], markers={k1: marker1}, tz="UTC", pricing_fp="fp1") == {}

    # Publish with new identity rebuilds and replaces stale entries
    s2, m2, sk2 = _make_serialized("s2")
    k2 = ("codex", "s2")
    marker2 = ("t2", 1, 2)
    assert cp_db.publish({k2: (marker2, "UTC", "fp1", s2, m2, sk2)}, live_keys={"codex": {"s1", "s2"}})
    loaded = cp_db.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="UTC", pricing_fp="fp1")
    assert set(loaded.keys()) == {k2}


def test_pruning_non_live_keys(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")

    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    s3, m3, sk3 = _make_serialized("c1")
    k1, k2, k3 = ("codex", "s1"), ("codex", "s2"), ("claude-code", "c1")
    mk = ("t", 1, 1)
    assert cp.publish(
        {
            k1: (mk, "UTC", "fp", s1, m1, sk1),
            k2: (mk, "UTC", "fp", s2, m2, sk2),
            k3: (mk, "UTC", "fp", s3, m3, sk3),
        },
        live_keys={"codex": {"s1", "s2"}, "claude-code": {"c1"}},
    )

    # Prune codex s2, leave claude-code untouched (omitted from live_keys)
    assert cp.publish({}, live_keys={"codex": {"s1"}})
    loaded = cp.load([k1, k2, k3], markers={k1: mk, k2: mk, k3: mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded.keys()) == {k1, k3}

    # Prune all claude-code with empty set
    assert cp.publish({}, live_keys={"codex": {"s1"}, "claude-code": set()})
    loaded2 = cp.load([k1, k2, k3], markers={k1: mk, k2: mk, k3: mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded2.keys()) == {k1}


def test_unsupported_value_and_row_cap_skipped(tmp_path: Path, caplog) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(
        cp_path,
        db_identity=(str(tmp_path / "usage.db"), 1, 1),
        code_fingerprint="v1",
        max_row_bytes=2000,
    )
    good, gm, gsk = _make_serialized("good")
    bad_val, bm, bsk = _make_serialized("bad_val")
    bad_val["unserializable"] = object()
    bad_val["title"] = "SECRET_TITLE_DO_NOT_LOG"
    oversized, om, osk = _make_serialized("oversized")
    oversized["big"] = "x" * 5000

    mk = ("t", 1, 1)
    with caplog.at_level("DEBUG", logger="src.entry_checkpoint"):
        assert cp.publish(
            {
                ("codex", "good"): (mk, "UTC", "fp", good, gm, gsk),
                ("codex", "bad_val"): (mk, "UTC", "fp", bad_val, bm, bsk),
                ("codex", "oversized"): (mk, "UTC", "fp", oversized, om, osk),
                ("codex", "bad_mk"): (("bad-marker", object()), "UTC", "fp", good, gm, gsk),
            },
            live_keys={"codex": {"good", "bad_val", "oversized", "bad_mk"}},
        )
    loaded = cp.load(
        [("codex", "good"), ("codex", "bad_val"), ("codex", "oversized"), ("codex", "bad_mk")],
        markers={("codex", "good"): mk, ("codex", "bad_val"): mk, ("codex", "oversized"): mk, ("codex", "bad_mk"): mk},
        tz="UTC",
        pricing_fp="fp",
    )
    assert set(loaded.keys()) == {("codex", "good")}
    assert cp.skipped_row_counts == {
        "bad_marker": 1,
        "encode_error": 1,
        "over_row_cap": 1,
        "decode_error": 0,
    }
    debug_msgs = [r.getMessage() for r in caplog.records if "entry_checkpoint" in r.name]
    assert any("UnsupportedValue" in msg and "skipped 3/4" in msg for msg in debug_msgs)
    assert all("SECRET_TITLE_DO_NOT_LOG" not in msg and "bad_val" not in msg for msg in debug_msgs)

    # A subsequent publish where all rows are rejected must preserve existing valid rows.
    assert cp.publish(
        {("codex", "bad_val"): (mk, "UTC", "fp", bad_val, bm, bsk)},
        live_keys={"codex": {"good", "bad_val"}},
    )
    loaded_after = cp.load([("codex", "good")], markers={("codex", "good"): mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded_after.keys()) == {("codex", "good")}


def test_size_cap_triggers_rebuild(tmp_path: Path, monkeypatch) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(
        cp_path,
        db_identity=(str(tmp_path / "usage.db"), 1, 1),
        code_fingerprint="v1",
        max_bytes=8192,
    )
    s1, m1, sk1 = _make_serialized("s1")
    s1["pad"] = "a" * 6000
    s2, m2, sk2 = _make_serialized("s2")
    mk = ("t", 1, 1)

    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}})
    assert cp_path.stat().st_size > 8192
    inode_before = cp_path.stat().st_ino

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    assert cp.publish({("codex", "s2"): (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}})

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == cp_path
    assert cp_path.stat().st_ino != inode_before
    loaded = cp.load([("codex", "s2")], markers={("codex", "s2"): mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded.keys()) == {("codex", "s2")}


def test_corrupt_file_load_returns_empty_and_publish_moves_aside_and_rebuilds(
    tmp_path: Path, monkeypatch
) -> None:
    cp_path = tmp_path / "ai-usage" / "entry-checkpoint.sqlite3"
    cp_path.parent.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cp_path.parent)
    first_payload = b"this is definitely not a sqlite database" * 20
    cp_path.write_bytes(first_payload)

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t", 1, 1)

    assert cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    assert not Path(f"{cp_path}.corrupt").exists()
    quarantined_first = [
        p for p in cp_path.parent.glob(f"{cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(quarantined_first) == 1
    assert quarantined_first[0].read_bytes() == first_payload

    loaded = cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded.keys()) == {("codex", "s1")}

    # A second corruption gets a distinct unique quarantine path and preserves the first.
    second_payload = b"second-corrupt-payload"
    cp_path.write_bytes(second_payload)
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True
    quarantined_all = [
        p for p in cp_path.parent.glob(f"{cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(quarantined_all) == 2
    assert quarantined_first[0].read_bytes() == first_payload
    second_files = [p for p in quarantined_all if p != quarantined_first[0]]
    assert len(second_files) == 1
    assert second_files[0].read_bytes() == second_payload


def test_busy_writer_returns_false_without_raising(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t", 1, 1)
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}})

    blocker = sqlite3.connect(cp_path, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_killed_subprocess_mid_transaction_preserves_committed_rows(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 1)
    cp = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="v1")

    s1, m1, sk1 = _make_serialized("committed")
    mk = ("t", 1, 1)
    assert cp.publish({("codex", "committed"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"committed"}})

    # Child starts an uncommitted WAL transaction writing a partial/uncommitted row and calls os._exit(1).
    script = (
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('PRAGMA journal_mode=WAL')\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute(\"INSERT INTO entries VALUES ('codex','uncommitted','[]','UTC','fp','[]','\\\"k\\\"','{}',X'')\")\n"
        "os._exit(1)\n"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(cp_path)], cwd=str(REPO_ROOT), check=False)
    assert proc.returncode == 1

    loaded = cp.load(
        [("codex", "committed"), ("codex", "uncommitted")],
        markers={("codex", "committed"): mk, ("codex", "uncommitted"): mk},
        tz="UTC",
        pricing_fp="fp",
    )
    assert set(loaded.keys()) == {("codex", "committed")}


def test_concurrent_writer_processes_no_corruption(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 1)
    cp = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="v1")
    s_init, m_init, sk_init = _make_serialized("s0")
    mk = ("t", 1, 1)
    assert cp.publish({("codex", "s0"): (mk, "UTC", "fp", s_init, m_init, sk_init)}, live_keys={"codex": {"s0"}})

    worker = (
        "import sys\n"
        "from src.entry_checkpoint import EntryCheckpoint\n"
        "cp_path, db_path, idx = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "cp = EntryCheckpoint(cp_path, db_identity=(db_path, 1, 1), code_fingerprint='v1')\n"
        "for round_no in range(5):\n"
        "    sid = f'w{idx}-{round_no}'\n"
        "    ser = {'id': sid, 'tool': 'codex', 'total_tokens': 100}\n"
        "    cp.publish({('codex', sid): (('t', 1, 1), 'UTC', 'fp', ser, frozenset({('codex', 'gpt-6-luna')}), sid)}, live_keys={'codex': {'s0', sid}})\n"
    )
    p1 = subprocess.Popen([sys.executable, "-c", worker, str(cp_path), str(tmp_path / "usage.db"), "1"], cwd=str(REPO_ROOT))
    p2 = subprocess.Popen([sys.executable, "-c", worker, str(cp_path), str(tmp_path / "usage.db"), "2"], cwd=str(REPO_ROOT))
    assert p1.wait(timeout=20) == 0
    assert p2.wait(timeout=20) == 0

    conn = sqlite3.connect(cp_path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()

    loaded = cp.load([("codex", "s0")], markers={("codex", "s0"): mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded.keys()) == {("codex", "s0")}


def test_permissions_0700_dir_and_0600_file(tmp_path: Path) -> None:
    cp_path = tmp_path / "private-cache" / "entry-checkpoint.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t", 1, 1)
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}})

    assert (cp_path.parent.stat().st_mode & 0o777) == 0o700
    assert (cp_path.stat().st_mode & 0o777) == 0o600


def test_simulated_oserror_swallowed_and_logged_once(tmp_path: Path, monkeypatch, caplog) -> None:
    cp_path = tmp_path / "ro-dir" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t", 1, 1)

    def fail_replace(_src, _dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail_replace)
    with caplog.at_level("WARNING"):
        assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False
        assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False

    checkpoint_warnings = [r for r in caplog.records if "entry_checkpoint" in r.name]
    assert len(checkpoint_warnings) == 1
    assert cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}


def test_empty_zero_byte_file_and_chunked_queries(tmp_path: Path, monkeypatch) -> None:
    cp_path = tmp_path / "ai-usage" / "entry-checkpoint.sqlite3"
    cp_path.parent.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cp_path.parent)
    cp_path.write_bytes(b"")

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    mk = ("t", 1, 1)
    assert cp.load([("codex", "s0")], markers={("codex", "s0"): mk}, tz="UTC", pricing_fp="fp") == {}

    # Publish >1100 entries (> SQLite 999 bind-parameter limit) and verify chunked load & prune.
    base_ser, _, _ = _make_serialized("s-0")
    upserts = {}
    live = set()
    markers = {}
    for i in range(1100):
        sid = f"s-{i}"
        key = ("codex", sid)
        live.add(sid)
        markers[key] = mk
        ser = {**base_ser, "id": sid}
        upserts[key] = (mk, "UTC", "fp", ser, frozenset(), sid)

    assert cp.publish(upserts, live_keys={"codex": live}) is True
    loaded = cp.load(list(markers.keys()), markers=markers, tz="UTC", pricing_fp="fp")
    assert len(loaded) == 1100

    # Prune >600 entries in a single publish.
    keep = {f"s-{i}" for i in range(450)}
    assert cp.publish({}, live_keys={"codex": keep}) is True
    loaded_after = cp.load(list(markers.keys()), markers=markers, tz="UTC", pricing_fp="fp")
    assert len(loaded_after) == 450


def test_load_supports_callable_pricing_fp_and_has_non_live(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")

    s1, m1, sk1 = _make_serialized("s1", model="gpt-6-luna")
    s2, m2, sk2 = _make_serialized("s2", model="gpt-5.6-sol")
    k1, k2 = ("codex", "s1"), ("codex", "s2")
    mk = ("t", 1, 1)

    assert cp.publish(
        {
            k1: (mk, "UTC", "fp-luna", s1, m1, sk1),
            k2: (mk, "UTC", "fp-sol-old", s2, m2, sk2),
        },
        live_keys={"codex": {"s1", "s2"}},
    )

    seen_models: list[frozenset] = []

    def resolver(used_models: frozenset) -> str:
        seen_models.append(used_models)
        if ("codex", "gpt-6-luna") in used_models:
            return "fp-luna"
        return "fp-sol-new"

    loaded = cp.load([k1, k2], markers={k1: mk, k2: mk}, tz="UTC", pricing_fp=resolver)
    assert set(loaded.keys()) == {k1}
    assert frozenset({("codex", "gpt-6-luna")}) in seen_models
    assert frozenset({("codex", "gpt-5.6-sol")}) in seen_models

    assert cp.has_non_live({"codex": {"s1", "s2"}}) is False
    assert cp.has_non_live({"codex": {"s1"}}) is True


def test_rebuild_holds_lock_preventing_stale_wal_from_concurrent_writer(
    tmp_path: Path, monkeypatch
) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 1)
    cp1 = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="v1")
    cp2 = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="v2")

    s1, m1, sk1 = _make_serialized("s1")
    s_stale, m_stale, sk_stale = _make_serialized("stale")
    s2, m2, sk2 = _make_serialized("s2")
    mk = ("t", 1, 1)

    assert cp1.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    real_replace = os.replace
    interleaved_results: dict[str, object] = {}

    def interleave_before_replace(src, dst):
        if Path(dst) == cp_path and not interleaved_results:
            # 1) Concurrent EntryCheckpoint writer must see busy -> False.
            interleaved_results["cp1_publish"] = cp1.publish(
                {("codex", "stale"): (mk, "UTC", "fp", s_stale, m_stale, sk_stale)},
                live_keys={"codex": {"s1", "stale"}},
            )
            # 2) Concurrent raw sqlite3 writer on the old inode must also be blocked by old_conn's lock.
            raw = sqlite3.connect(cp_path, timeout=0.05, isolation_level=None)
            try:
                raw.execute("PRAGMA journal_mode = WAL")
                try:
                    raw.execute("BEGIN IMMEDIATE")
                    interleaved_results["raw_locked"] = False
                    raw.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    interleaved_results["raw_locked"] = True
            finally:
                raw.close()
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", interleave_before_replace)
    assert cp2.publish({("codex", "s2"): (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}}) is True

    assert interleaved_results == {"cp1_publish": False, "raw_locked": True}
    loaded = cp2.load(
        [("codex", "s1"), ("codex", "stale"), ("codex", "s2")],
        markers={("codex", "s1"): mk, ("codex", "stale"): mk, ("codex", "s2"): mk},
        tz="UTC",
        pricing_fp="fp",
    )
    assert set(loaded.keys()) == {("codex", "s2")}

    conn = sqlite3.connect(cp_path)
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        rows = {(r[0], r[1]) for r in conn.execute("SELECT source_key, original_id FROM entries").fetchall()}
        assert rows == {("codex", "s2")}
    finally:
        conn.close()


def test_rebuild_two_processes_no_stale_wal_race(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_path = tmp_path / "usage.db"
    cp1 = EntryCheckpoint(cp_path, db_identity=(str(db_path), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t", 1, 1)
    assert cp1.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    ready_flag = tmp_path / "ready.flag"
    go_flag = tmp_path / "go.flag"

    rebuilder_script = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "from src.entry_checkpoint import EntryCheckpoint\n"
        "cp_path, db_path, ready_p, go_p = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])\n"
        "real_replace = os.replace\n"
        "def hooked_replace(src, dst):\n"
        "    if Path(dst) == Path(cp_path):\n"
        "        ready_p.write_text('1')\n"
        "        deadline = time.monotonic() + 5.0\n"
        "        while not go_p.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.01)\n"
        "    return real_replace(src, dst)\n"
        "os.replace = hooked_replace\n"
        "cp2 = EntryCheckpoint(cp_path, db_identity=(db_path, 1, 1), code_fingerprint='v2')\n"
        "ser = {'id': 's2', 'tool': 'codex', 'total_tokens': 10}\n"
        "ok = cp2.publish({('codex', 's2'): (('t', 1, 1), 'UTC', 'fp', ser, frozenset({('codex', 'gpt-6-luna')}), 's2')}, live_keys={'codex': {'s2'}})\n"
        "assert ok is True\n"
    )
    proc_rebuild = subprocess.Popen(
        [sys.executable, "-c", rebuilder_script, str(cp_path), str(db_path), str(ready_flag), str(go_flag)],
        cwd=str(REPO_ROOT),
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready_flag.exists()

        # Concurrent process tries to publish a stale row while rebuild is paused right before os.replace.
        writer_script = (
            "import sys\n"
            "from src.entry_checkpoint import EntryCheckpoint\n"
            "cp = EntryCheckpoint(sys.argv[1], db_identity=(sys.argv[2], 1, 1), code_fingerprint='v1')\n"
            "ser = {'id': 'stale', 'tool': 'codex', 'total_tokens': 99}\n"
            "ok = cp.publish({('codex', 'stale'): (('t', 1, 1), 'UTC', 'fp', ser, frozenset({('codex', 'gpt-6-luna')}), 'stale')}, live_keys={'codex': {'s1', 'stale'}})\n"
            "sys.exit(0 if ok is False else 2)\n"
        )
        proc_writer = subprocess.run(
            [sys.executable, "-c", writer_script, str(cp_path), str(db_path)],
            cwd=str(REPO_ROOT),
            timeout=5,
            check=False,
        )
        assert proc_writer.returncode == 0
    finally:
        go_flag.write_text("1")
        assert proc_rebuild.wait(timeout=10) == 0

    conn = sqlite3.connect(cp_path)
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        rows = {(r[0], r[1]) for r in conn.execute("SELECT source_key, original_id FROM entries").fetchall()}
        assert rows == {("codex", "s2")}
    finally:
        conn.close()


def test_writer_aborts_if_path_inode_changes_before_lock(tmp_path: Path, monkeypatch) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    db_id = (str(tmp_path / "usage.db"), 1, 1)
    cp = EntryCheckpoint(cp_path, db_identity=db_id, code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    s_new, m_new, sk_new = _make_serialized("s_new")
    s_stale, m_stale, sk_stale = _make_serialized("s_stale")
    mk = ("t", 1, 1)

    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    # Prepare a replacement DB inode on the side.
    alt_path = tmp_path / "ai-usage" / "alt.sqlite3"
    cp_alt = EntryCheckpoint(alt_path, db_identity=db_id, code_fingerprint="v1")
    assert cp_alt.publish({("codex", "s_new"): (mk, "UTC", "fp", s_new, m_new, sk_new)}, live_keys={"codex": {"s_new"}}) is True

    real_connect = sqlite3.connect
    swapped = False

    class SwappingConnProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            nonlocal swapped
            if not swapped and isinstance(sql, str) and sql.strip().upper() == "BEGIN IMMEDIATE":
                swapped = True
                os.replace(alt_path, cp_path)
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def hooked_connect(database, *args, **kwargs):
        inner = real_connect(database, *args, **kwargs)
        if not swapped and Path(str(database)) == cp_path and "uri" not in kwargs:
            return SwappingConnProxy(inner)
        return inner

    monkeypatch.setattr(sqlite3, "connect", hooked_connect)
    ok = cp.publish({("codex", "s_stale"): (mk, "UTC", "fp", s_stale, m_stale, sk_stale)}, live_keys={"codex": {"s_stale"}})
    assert ok is False

    loaded = cp.load(
        [("codex", "s_new"), ("codex", "s_stale")],
        markers={("codex", "s_new"): mk, ("codex", "s_stale"): mk},
        tz="UTC",
        pricing_fp="fp",
    )
    assert set(loaded.keys()) == {("codex", "s_new")}


def test_sidecars_0600_immediately_and_during_open_transaction_under_022_umask(
    tmp_path: Path, monkeypatch
) -> None:
    old_umask = os.umask(0o022)
    try:
        # 1) Existing app-managed cache parent created with 0755 is tightened to 0700; arbitrary parent is not.
        ai_dir = tmp_path / "ai-usage"
        ai_dir.mkdir(mode=0o755)
        os.chmod(ai_dir, 0o755)
        monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: ai_dir)
        cp_path = ai_dir / "entry-checkpoint.sqlite3"

        user_dir = tmp_path / "user-provided-dir"
        user_dir.mkdir(mode=0o755)
        os.chmod(user_dir, 0o755)
        user_cp_path = user_dir / "entry-checkpoint.sqlite3"

        cp_user = EntryCheckpoint(user_cp_path, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
        s1, m1, sk1 = _make_serialized("s1")
        s2, m2, sk2 = _make_serialized("s2")
        mk = ("t", 1, 1)
        assert cp_user.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True
        assert stat.S_IMODE(user_dir.stat().st_mode) == 0o755

        cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
        assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True
        assert stat.S_IMODE(ai_dir.stat().st_mode) == 0o700
        for p in ai_dir.iterdir():
            assert stat.S_IMODE(p.stat().st_mode) == 0o600, f"{p.name} mode was {oct(stat.S_IMODE(p.stat().st_mode))}"

        # 2) During an open incremental publish transaction (before COMMIT), sidecars (-wal/-shm/db/lock) must be 0600.
        observed_mid_tx: dict[str, int] = {}
        real_prune = EntryCheckpoint._prune_non_live

        def spy_prune(self, conn, live_keys):
            for p in ai_dir.iterdir():
                observed_mid_tx[p.name] = stat.S_IMODE(p.stat().st_mode)
            return real_prune(self, conn, live_keys)

        monkeypatch.setattr(EntryCheckpoint, "_prune_non_live", spy_prune)
        assert cp.publish({("codex", "s2"): (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s1", "s2"}}) is True
        assert f"{cp_path.name}-wal" in observed_mid_tx
        assert f"{cp_path.name}-shm" in observed_mid_tx
        for name, mode in observed_mid_tx.items():
            assert mode == 0o600, f"mid-tx {name} mode was {oct(mode)}"

        # 3) Load on cleanly closed DB must also not leave 0644 -wal/-shm sidecars.
        loaded = cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp")
        assert set(loaded.keys()) == {("codex", "s1")}
        for p in ai_dir.iterdir():
            assert stat.S_IMODE(p.stat().st_mode) == 0o600, f"post-load {p.name} mode was {oct(stat.S_IMODE(p.stat().st_mode))}"
    finally:
        os.umask(old_umask)


def test_load_and_publish_surrogate_path_and_overflow_never_raise(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    # Surrogate-escaped path must never raise UnicodeEncodeError in load, has_non_live, or publish.
    surr_path = Path(os.fsdecode(os.fsencode(tmp_path) + b"/bad\xffdir/cp\xfe.sqlite3"))
    cp_surr = EntryCheckpoint(surr_path, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
    mk = ("t", 1, 1)
    s1, m1, sk1 = _make_serialized("s1")

    assert cp_surr.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
    assert cp_surr.has_non_live({"codex": {"s1"}}) is False
    assert cp_surr.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False

    # Also verify non-sqlite exceptions (e.g. OverflowError, UnicodeEncodeError) are caught and logged once.
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    import src.entry_checkpoint as ckpt_mod

    def raise_overflow(*_a, **_kw):
        raise OverflowError("Python int too large to convert to SQLite INTEGER")

    monkeypatch.setattr(ckpt_mod, "FORMAT_VERSION", 2**64)
    caplog.clear()
    with caplog.at_level("WARNING"):
        # Force OverflowError during SQLite bind of FORMAT_VERSION >= 2**63 on rebuild
        cp_bad_ver = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "u.db"), 1, 2), code_fingerprint="v1")
        assert cp_bad_ver.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False
        assert cp_bad_ver.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False
    assert len([r for r in caplog.records if "entry_checkpoint" in r.name]) == 1

    monkeypatch.setattr(ckpt_mod, "quote", lambda *_a, **_kw: (_ for _ in ()).throw(UnicodeEncodeError("utf-8", "\udcff", 0, 1, "surrogates not allowed")))
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
        assert cp.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
    assert len([r for r in caplog.records if "entry_checkpoint" in r.name]) == 1

    monkeypatch.setattr(ckpt_mod, "encode_entry", raise_overflow)
    assert cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is False


def test_single_large_publish_bounded_by_small_max_bytes_deterministically(tmp_path: Path) -> None:
    max_bytes = 65_536
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(
        cp_path,
        db_identity=(str(tmp_path / "u.db"), 1, 1),
        code_fingerprint="v1",
        max_bytes=max_bytes,
    )
    upserts = {}
    markers = {}
    live = set()
    for i in range(40):
        sid = f"s-{i:03d}"
        s, m, _ = _make_serialized(sid)
        s["pad"] = "a" * 1500
        sk = f"2026-09-16T00:{i:02d}:00+00:00"
        mk = ("t", 1, i)
        key = ("codex", sid)
        upserts[key] = (mk, "UTC", "fp", s, m, sk)
        markers[key] = mk
        live.add(sid)

    assert cp.publish(upserts, live_keys={"codex": live}) is True
    assert cp_path.stat().st_size <= max_bytes

    loaded = cp.load(list(markers.keys()), markers=markers, tz="UTC", pricing_fp="fp")
    assert 0 < len(loaded) < len(upserts)
    # Highest-priority (newest sort_key) rows kept; deterministic across fresh rebuild.
    assert ("codex", "s-039") in loaded
    assert ("codex", "s-000") not in loaded

    cp_path_2 = tmp_path / "ai-usage" / "cp2.sqlite3"
    cp_det = EntryCheckpoint(
        cp_path_2,
        db_identity=(str(tmp_path / "u.db"), 1, 1),
        code_fingerprint="v1",
        max_bytes=max_bytes,
    )
    assert cp_det.publish(upserts, live_keys={"codex": live}) is True
    loaded_det = cp_det.load(list(markers.keys()), markers=markers, tz="UTC", pricing_fp="fp")
    assert set(loaded_det.keys()) == set(loaded.keys())


def test_incremental_publish_checks_current_plus_incoming_before_inserting(
    tmp_path: Path, monkeypatch
) -> None:
    max_bytes = 65_536
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(
        cp_path,
        db_identity=(str(tmp_path / "u.db"), 1, 1),
        code_fingerprint="v1",
        max_bytes=max_bytes,
    )
    mk = ("t", 1, 1)

    batch1 = {}
    markers = {}
    live = set()
    for i in range(10):
        sid = f"old-{i:02d}"
        s, m, _ = _make_serialized(sid)
        s["pad"] = "a" * 1000
        sk = f"2026-09-15T00:{i:02d}:00+00:00"
        key = ("codex", sid)
        batch1[key] = (mk, "UTC", "fp", s, m, sk)
        markers[key] = mk
        live.add(sid)

    assert cp.publish(batch1, live_keys={"codex": set(live)}) is True
    assert cp_path.stat().st_size <= max_bytes

    batch2 = {}
    for i in range(25):
        sid = f"new-{i:02d}"
        s, m, _ = _make_serialized(sid)
        s["pad"] = "b" * 1000
        sk = f"2026-09-16T00:{i:02d}:00+00:00"
        key = ("codex", sid)
        batch2[key] = (mk, "UTC", "fp", s, m, sk)
        markers[key] = mk
        live.add(sid)

    replace_calls: list[Path] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replace_calls.append(Path(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    assert cp.publish(batch2, live_keys={"codex": set(live)}) is True
    assert cp_path in replace_calls
    assert cp_path.stat().st_size <= max_bytes

    loaded = cp.load(list(markers.keys()), markers=markers, tz="UTC", pricing_fp="fp")
    assert ("codex", "new-24") in loaded


def test_symlink_at_checkpoint_path_refused_and_logged_once(tmp_path: Path, caplog) -> None:
    real_db = tmp_path / "real.sqlite3"
    cp_real = EntryCheckpoint(real_db, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    mk = ("t", 1, 1)
    assert cp_real.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True

    link_path = tmp_path / "ai-usage" / "cp.sqlite3"
    link_path.parent.mkdir(parents=True, mode=0o700)
    os.symlink(real_db, link_path)

    cp_link = EntryCheckpoint(link_path, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
    with caplog.at_level("WARNING"):
        assert cp_link.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
        assert cp_link.has_non_live({"codex": {"s1"}}) is False
        assert cp_link.publish({("codex", "s2"): (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}}) is False

    assert len([r for r in caplog.records if "entry_checkpoint" in r.name]) == 1
    assert link_path.is_symlink()
    loaded_real = cp_real.load([("codex", "s1"), ("codex", "s2")], markers={("codex", "s1"): mk, ("codex", "s2"): mk}, tz="UTC", pricing_fp="fp")
    assert set(loaded_real.keys()) == {("codex", "s1")}

    # Dangling symlink must also be refused (not overwritten or created at target).
    dangling_target = tmp_path / "missing-target.sqlite3"
    dangling_link = tmp_path / "ai-usage" / "dangling.sqlite3"
    os.symlink(dangling_target, dangling_link)
    cp_dangling = EntryCheckpoint(dangling_link, db_identity=(str(tmp_path / "u.db"), 1, 1), code_fingerprint="v1")
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert cp_dangling.load([("codex", "s1")], markers={("codex", "s1"): mk}, tz="UTC", pricing_fp="fp") == {}
        assert cp_dangling.publish({("codex", "s2"): (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}}) is False
    assert len([r for r in caplog.records if "entry_checkpoint" in r.name]) == 1
    assert dangling_link.is_symlink()
    assert not dangling_target.exists()


# --- never touch files that are not positively our checkpoint -------------------------


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_usage_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, payload TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('a', 'precious')")
    conn.commit()
    conn.close()


def _load_and_publish(cp: EntryCheckpoint) -> bool:
    mk = ("t", 1, 1)
    key = ("codex", "s1")
    s1, m1, sk1 = _make_serialized("s1")
    assert cp.load([key], markers={key: mk}, tz="UTC", pricing_fp="fp") == {}
    return cp.publish({key: (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}})


def _assert_untouched(path: Path, digest: str) -> None:
    assert _sha256(path) == digest
    assert not list(path.parent.glob(f"{path.name}.corrupt*"))
    assert not Path(f"{path}-wal").exists()
    assert not list(path.parent.glob(f".{path.name}.*.tmp"))


def test_checkpoint_path_equal_to_usage_db_is_refused_and_untouched(tmp_path: Path, caplog) -> None:
    usage = tmp_path / "usage.db"
    _make_usage_db(usage)
    digest = _sha256(usage)

    cp = EntryCheckpoint(usage, db_identity=db_identity_for(usage), code_fingerprint="v1")
    with caplog.at_level(logging.WARNING, logger="src.entry_checkpoint"):
        assert _load_and_publish(cp) is False
        assert cp.has_non_live({"codex": {"x"}}) is False
        assert cp.publish({}, live_keys={}) is False
    _assert_untouched(usage, digest)
    assert len([r for r in caplog.records if "Refusing" in r.getMessage()]) == 1


def test_checkpoint_path_via_symlinked_dir_to_usage_db_is_refused(tmp_path: Path) -> None:
    usage = tmp_path / "real" / "usage.db"
    usage.parent.mkdir()
    _make_usage_db(usage)
    digest = _sha256(usage)
    alias_dir = tmp_path / "alias"
    alias_dir.symlink_to(usage.parent)

    cp = EntryCheckpoint(alias_dir / "usage.db", db_identity=db_identity_for(usage), code_fingerprint="v1")
    assert _load_and_publish(cp) is False
    _assert_untouched(usage, digest)


def test_hardlink_to_usage_db_is_refused_and_untouched(tmp_path: Path) -> None:
    usage = tmp_path / "usage.db"
    _make_usage_db(usage)
    digest = _sha256(usage)
    link = tmp_path / "cache" / "entry-checkpoint.sqlite3"
    link.parent.mkdir()
    os.link(usage, link)

    cp = EntryCheckpoint(link, db_identity=db_identity_for(usage), code_fingerprint="v1")
    assert _load_and_publish(cp) is False
    assert _sha256(usage) == digest
    assert _sha256(link) == digest
    assert not list(link.parent.glob(f"{link.name}.corrupt*"))


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_usage_db_sidecar_names_are_refused(tmp_path: Path, suffix: str) -> None:
    usage = tmp_path / "usage.db"
    _make_usage_db(usage)
    digest = _sha256(usage)
    sidecar = Path(f"{usage}{suffix}")
    sidecar.write_bytes(b"live sidecar bytes")

    cp = EntryCheckpoint(sidecar, db_identity=db_identity_for(usage), code_fingerprint="v1")
    assert _load_and_publish(cp) is False
    assert sidecar.read_bytes() == b"live sidecar bytes"
    assert _sha256(usage) == digest
    assert not list(sidecar.parent.glob(f"{sidecar.name}.corrupt*"))


def test_path_inside_usage_db_backups_dir_is_refused(tmp_path: Path) -> None:
    usage = tmp_path / "usage.db"
    _make_usage_db(usage)
    backups = tmp_path / "backups"
    backups.mkdir()
    snapshot = backups / "usage-2026-12-01.db"
    _make_usage_db(snapshot)
    digest = _sha256(snapshot)

    cp = EntryCheckpoint(snapshot, db_identity=db_identity_for(usage), code_fingerprint="v1")
    assert _load_and_publish(cp) is False
    _assert_untouched(snapshot, digest)

    fresh = EntryCheckpoint(backups / "new.sqlite3", db_identity=db_identity_for(usage), code_fingerprint="v1")
    assert _load_and_publish(fresh) is False
    assert not (backups / "new.sqlite3").exists()


def test_foreign_sqlite_db_without_meta_is_refused_and_untouched(tmp_path: Path, caplog) -> None:
    other = tmp_path / "other.db"
    _make_usage_db(other)
    digest = _sha256(other)

    cp = EntryCheckpoint(other, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    with caplog.at_level(logging.WARNING, logger="src.entry_checkpoint"):
        assert _load_and_publish(cp) is False
        assert cp.publish({}, live_keys={}) is False
    _assert_untouched(other, digest)
    assert len([r for r in caplog.records if "Refusing" in r.getMessage()]) == 1


def test_foreign_wal_mode_sqlite_db_is_not_modified(tmp_path: Path) -> None:
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    digest = _sha256(other)

    cp = EntryCheckpoint(other, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    assert _load_and_publish(cp) is False
    _assert_untouched(other, digest)


def test_garbage_file_outside_cache_dir_is_refused_and_untouched(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: tmp_path / "cache")
    for name, payload in (("notes.txt", b"my important notes\n" * 10), ("empty.bin", b"")):
        victim = tmp_path / name
        victim.write_bytes(payload)
        cp = EntryCheckpoint(victim, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
        assert _load_and_publish(cp) is False
        assert victim.read_bytes() == payload
        assert not list(victim.parent.glob(f"{victim.name}.corrupt*"))


def test_garbage_file_inside_cache_dir_is_quarantined_not_deleted(tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)
    cp_path = cache / "entry-checkpoint.sqlite3"
    cp_path.write_bytes(b"junk that is not sqlite" * 5)

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    assert _load_and_publish(cp) is True
    quarantined = [
        p for p in cache.glob(f"{cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == b"junk that is not sqlite" * 5
    key = ("codex", "s1")
    assert set(cp.load([key], markers={key: ("t", 1, 1)}, tz="UTC", pricing_fp="fp")) == {key}


def test_our_own_file_with_old_format_version_is_rebuilt(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    key = ("codex", "s1")
    mk = ("t", 1, 1)
    s1, m1, sk1 = _make_serialized("s1")
    assert cp.publish({key: (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}})

    conn = sqlite3.connect(cp_path)
    conn.execute("UPDATE meta SET format_version = 0")
    conn.commit()
    conn.close()
    assert cp.load([key], markers={key: mk}, tz="UTC", pricing_fp="fp") == {}

    s2, m2, sk2 = _make_serialized("s2")
    key2 = ("codex", "s2")
    assert cp.publish({key2: (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s1", "s2"}})
    assert set(cp.load([key, key2], markers={key: mk, key2: mk}, tz="UTC", pricing_fp="fp")) == {key2}
    assert not list(cp_path.parent.glob(f"{cp_path.name}.corrupt*"))


def _damage_body(path: Path) -> None:
    data = bytearray(path.read_bytes())
    for index in range(100, min(len(data), 400)):
        data[index] = 0xFF
    path.write_bytes(bytes(data))
    for sidecar in ("-wal", "-shm"):
        Path(f"{path}{sidecar}").unlink(missing_ok=True)


def _publish_valid_checkpoint(cp_path: Path, tmp_path: Path) -> EntryCheckpoint:
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    key = ("codex", "s1")
    serialized, models, sort_key = _make_serialized("s1")
    assert cp.publish({key: (("t", 1, 1), "UTC", "fp", serialized, models, sort_key)}, {"codex": {"s1"}})
    return cp


def test_valid_header_damaged_body_inside_cache_dir_self_heals(tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)
    cp_path = cache / "entry-checkpoint.sqlite3"
    cp = _publish_valid_checkpoint(cp_path, tmp_path)
    _damage_body(cp_path)
    damaged = cp_path.read_bytes()

    assert _load_and_publish(cp) is True
    quarantined = [
        p for p in cache.glob(f"{cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == damaged  # moved aside, never deleted
    key = ("codex", "s1")
    assert set(cp.load([key], markers={key: ("t", 1, 1)}, tz="UTC", pricing_fp="fp")) == {key}


def test_valid_header_damaged_body_is_refused_outside_cache_dir_or_foreign_name(
    tmp_path: Path, monkeypatch
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for victim in (elsewhere / "entry-checkpoint.sqlite3", cache / "someone-elses.sqlite3"):
        _publish_valid_checkpoint(victim, tmp_path)
        _damage_body(victim)
        digest = hashlib.sha256(victim.read_bytes()).hexdigest()
        cp = EntryCheckpoint(victim, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
        assert _load_and_publish(cp) is False
        assert hashlib.sha256(victim.read_bytes()).hexdigest() == digest
        assert not list(victim.parent.glob(f"{victim.name}.corrupt*"))


def test_unrecognized_file_in_cache_dir_with_sidecars_is_refused_and_untouched(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)

    # Case 1: garbage (non-SQLite) bytes under a non-checkpoint filename with -wal/-shm neighbours.
    garbage_victim = cache / "custom-notes.sqlite3"
    garbage_payload = b"important unrelated notes" * 10
    garbage_wal_payload = b"unrelated wal bytes"
    garbage_shm_payload = b"unrelated shm bytes"
    garbage_victim.write_bytes(garbage_payload)
    Path(f"{garbage_victim}-wal").write_bytes(garbage_wal_payload)
    Path(f"{garbage_victim}-shm").write_bytes(garbage_shm_payload)

    cp_garbage = EntryCheckpoint(
        garbage_victim, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1"
    )
    with caplog.at_level(logging.WARNING, logger="src.entry_checkpoint"):
        assert _load_and_publish(cp_garbage) is False
        assert cp_garbage.has_non_live({"codex": {"s1"}}) is False
        assert cp_garbage.publish({}, live_keys={}) is False

    assert garbage_victim.read_bytes() == garbage_payload
    assert Path(f"{garbage_victim}-wal").read_bytes() == garbage_wal_payload
    assert Path(f"{garbage_victim}-shm").read_bytes() == garbage_shm_payload
    assert not list(cache.glob(f"{garbage_victim.name}.corrupt*"))
    assert len([r for r in caplog.records if "Refusing" in r.getMessage()]) == 1

    # Case 2: SQLite header + damaged body under a non-checkpoint filename with -wal/-shm neighbours.
    damaged_victim = cache / "someone-elses.sqlite3"
    _publish_valid_checkpoint(damaged_victim, tmp_path)
    _damage_body(damaged_victim)
    damaged_payload = damaged_victim.read_bytes()
    damaged_wal_payload = b"foreign wal data"
    damaged_shm_payload = b"foreign shm data"
    Path(f"{damaged_victim}-wal").write_bytes(damaged_wal_payload)
    Path(f"{damaged_victim}-shm").write_bytes(damaged_shm_payload)

    cp_damaged = EntryCheckpoint(
        damaged_victim, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1"
    )
    assert _load_and_publish(cp_damaged) is False
    assert damaged_victim.read_bytes() == damaged_payload
    assert Path(f"{damaged_victim}-wal").read_bytes() == damaged_wal_payload
    assert Path(f"{damaged_victim}-shm").read_bytes() == damaged_shm_payload
    assert not list(cache.glob(f"{damaged_victim.name}.corrupt*"))


def test_quarantine_never_overwrites_existing_corrupt_files(tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)
    cp_path = cache / "entry-checkpoint.sqlite3"

    # Freeze UTC timestamp so candidate-0 collides deterministically with a pre-existing file.
    fixed_stamp = "20261207T040000Z"
    real_strftime = time.strftime

    def fake_strftime(fmt, t=None):
        if fmt == "%Y%m%dT%H%M%SZ":
            return fixed_stamp
        return real_strftime(fmt, t) if t is not None else real_strftime(fmt)

    monkeypatch.setattr(entry_checkpoint.time, "strftime", fake_strftime)

    pid = os.getpid()
    existing_fixed = Path(f"{cp_path}.corrupt")
    existing_ts = Path(f"{cp_path}.corrupt-{fixed_stamp}-{pid}")
    existing_ts_1_wal = Path(f"{cp_path}.corrupt-{fixed_stamp}-{pid}-1-wal")
    existing_fixed.write_bytes(b"preexisting-fixed")
    existing_ts.write_bytes(b"preexisting-ts-0")
    existing_ts_1_wal.write_bytes(b"preexisting-sidecar-1")

    corrupt_payload = b"newly-corrupted-checkpoint" * 10
    cp_path.write_bytes(corrupt_payload)

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    assert _load_and_publish(cp) is True

    # None of the pre-existing files were overwritten or modified.
    assert existing_fixed.read_bytes() == b"preexisting-fixed"
    assert existing_ts.read_bytes() == b"preexisting-ts-0"
    assert existing_ts_1_wal.read_bytes() == b"preexisting-sidecar-1"

    # Quarantined payload landed at -2 (skipped -0 due to file, -1 due to -wal sidecar).
    expected_new = Path(f"{cp_path}.corrupt-{fixed_stamp}-{pid}-2")
    assert expected_new.read_bytes() == corrupt_payload
    assert stat.S_IMODE(expected_new.stat().st_mode) == 0o600


def test_quarantine_moves_sidecars_with_same_unique_stem_and_0600(tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: cache)
    cp_path = cache / "entry-checkpoint.sqlite3"

    cp = _publish_valid_checkpoint(cp_path, tmp_path)
    _damage_body(cp_path)
    damaged_payload = cp_path.read_bytes()
    wal_payload = b"stale-wal-bytes-that-must-not-be-lost-or-replayed"
    shm_payload = b"stale-shm-bytes"
    wal_path = Path(f"{cp_path}-wal")
    shm_path = Path(f"{cp_path}-shm")
    wal_path.write_bytes(wal_payload)
    shm_path.write_bytes(shm_payload)
    os.chmod(cp_path, 0o644)
    os.chmod(wal_path, 0o644)
    os.chmod(shm_path, 0o644)

    s2, m2, sk2 = _make_serialized("s2")
    k2 = ("codex", "s2")
    mk = ("t", 1, 1)
    assert cp.publish({k2: (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}}) is True

    # Rebuilt checkpoint only has s2 (not s1 / stale WAL).
    loaded = cp.load(
        [("codex", "s1"), k2],
        markers={("codex", "s1"): mk, k2: mk},
        tz="UTC",
        pricing_fp="fp",
    )
    assert set(loaded.keys()) == {k2}

    quarantined_mains = [
        p for p in cache.glob(f"{cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(quarantined_mains) == 1
    stem = quarantined_mains[0]
    q_wal = Path(f"{stem}-wal")
    q_shm = Path(f"{stem}-shm")
    assert stem.read_bytes() == damaged_payload
    assert q_wal.read_bytes() == wal_payload
    assert q_shm.read_bytes() == shm_payload
    for moved in (stem, q_wal, q_shm):
        assert stat.S_IMODE(moved.stat().st_mode) == 0o600

    # Quarantining a confirmed "ours" checkpoint on DatabaseError also moves sidecars and refuses symlinks.
    custom_cp_path = tmp_path / "elsewhere" / "custom.sqlite3"
    custom_cp = _publish_valid_checkpoint(custom_cp_path, tmp_path)
    Path(f"{custom_cp_path}-wal").write_bytes(b"ours-wal")
    Path(f"{custom_cp_path}-shm").write_bytes(b"ours-shm")
    custom_bytes = custom_cp_path.read_bytes()
    custom_cp._quarantine_corrupt()
    assert not custom_cp_path.exists()
    assert not Path(f"{custom_cp_path}-wal").exists()
    assert not Path(f"{custom_cp_path}-shm").exists()
    custom_q = [
        p for p in custom_cp_path.parent.glob(f"{custom_cp_path.name}.corrupt-*")
        if not p.name.endswith(("-wal", "-shm"))
    ]
    assert len(custom_q) == 1
    assert custom_q[0].read_bytes() == custom_bytes
    assert Path(f"{custom_q[0]}-wal").read_bytes() == b"ours-wal"
    assert Path(f"{custom_q[0]}-shm").read_bytes() == b"ours-shm"

    # Symlink sidecar next to a corrupt checkpoint must refuse quarantine and leave files untouched.
    cp_path.write_bytes(b"corrupt-with-symlink-wal")
    target_secret = tmp_path / "secret.txt"
    target_secret.write_bytes(b"do-not-move")
    wal_path.unlink(missing_ok=True)
    shm_path.unlink(missing_ok=True)
    os.symlink(target_secret, wal_path)
    assert cp.publish({k2: (mk, "UTC", "fp", s2, m2, sk2)}, live_keys={"codex": {"s2"}}) is False
    assert cp_path.read_bytes() == b"corrupt-with-symlink-wal"
    assert wal_path.is_symlink()
    assert target_secret.read_bytes() == b"do-not-move"


def test_rebuild_removes_only_our_stale_orphaned_temp_files(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "entry-checkpoint.sqlite3"
    cp_path.parent.mkdir(mode=0o700)
    old = time.time() - 3600
    stale = [
        cp_path.parent / ".entry-checkpoint.sqlite3.abc123.tmp",
        cp_path.parent / ".entry-checkpoint.sqlite3.abc123.tmp-wal",
        cp_path.parent / ".entry-checkpoint.sqlite3.abc123.tmp-shm",
    ]
    fresh = cp_path.parent / ".entry-checkpoint.sqlite3.fresh1.tmp"
    unrelated = [
        cp_path.parent / ".entry-checkpoint.sqlite3.notes.txt",
        cp_path.parent / "other.tmp",
        cp_path.parent / ".other-checkpoint.sqlite3.zzz.tmp",
    ]
    for path in (*stale, fresh, *unrelated):
        path.write_bytes(b"x")
    for path in (*stale, *unrelated):
        os.utime(path, (old, old))

    _publish_valid_checkpoint(cp_path, tmp_path)

    assert not any(path.exists() for path in stale)
    assert fresh.exists()
    assert all(path.exists() for path in unrelated)


def test_create_refuses_and_keeps_foreign_sidecars_next_to_absent_path(tmp_path: Path, caplog) -> None:
    cp_path = tmp_path / "ai-usage" / "override.sqlite3"
    cp_path.parent.mkdir()
    wal = Path(f"{cp_path}-wal")
    shm = Path(f"{cp_path}-shm")
    wal.write_bytes(b"other-db-wal")
    shm.write_bytes(b"other-db-shm")

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    with caplog.at_level(logging.WARNING, logger="src.entry_checkpoint"):
        assert _load_and_publish(cp) is False

    assert not cp_path.exists()
    assert wal.read_bytes() == b"other-db-wal"
    assert shm.read_bytes() == b"other-db-shm"
    assert not list(cp_path.parent.glob(f".{cp_path.name}.*.tmp*"))


def test_null_sort_key_row_is_skipped_as_decode_error_and_load_still_sorts(tmp_path: Path) -> None:
    cp_path = tmp_path / "ai-usage" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 100), code_fingerprint="code-v1")

    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    k1, k2 = ("codex", "s1"), ("codex", "s2")
    marker1, marker2 = ("t1", 1, 1), ("t2", 1, 2)
    assert cp.publish(
        {
            k1: (marker1, "UTC", "fp1", s1, m1, sk1),
            k2: (marker2, "UTC", "fp1", s2, m2, sk2),
        },
        live_keys={"codex": {"s1", "s2"}},
    )

    conn = sqlite3.connect(cp_path)
    (doc,) = conn.execute("SELECT doc FROM entries WHERE original_id = 's1'").fetchone()
    payload = json.loads(doc)
    payload["sort_key"] = None
    conn.execute("UPDATE entries SET doc = ? WHERE original_id = 's1'", (json.dumps(payload, separators=(",", ":")),))
    conn.commit()
    conn.close()

    loaded = cp.load([k1, k2], markers={k1: marker1, k2: marker2}, tz="UTC", pricing_fp="fp1")
    assert set(loaded.keys()) == {k2}
    assert all(type(entry[2]) is str for entry in loaded.values())
    assert cp.skipped_row_counts["decode_error"] == 1


def test_malformed_entry_missing_fields_or_id_mismatch_is_skipped_as_decode_error(tmp_path: Path) -> None:
    cp_path = tmp_path / "cache" / "cp.sqlite3"
    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 100), code_fingerprint="code-v1")

    s1, m1, sk1 = _make_serialized("s1")
    s2, m2, sk2 = _make_serialized("s2")
    s3, m3, sk3 = _make_serialized("s3")
    k1, k2, k3 = ("codex", "s1"), ("codex", "s2"), ("codex", "s3")
    marker1, marker2, marker3 = ("t1", 1, 1), ("t2", 1, 2), ("t3", 1, 3)
    assert cp.publish(
        {
            k1: (marker1, "UTC", "fp1", s1, m1, sk1),
            k2: (marker2, "UTC", "fp1", s2, m2, sk2),
            k3: (marker3, "UTC", "fp1", s3, m3, sk3),
        },
        live_keys={"codex": {"s1", "s2", "s3"}},
    )

    conn = sqlite3.connect(cp_path)
    # 1) Valid sort_key string, but missing timestamps, usage_events, and token counts.
    missing_fields_doc = json.dumps(
        {
            "v": 1,
            "serialized": {"id": "s1", "tool": "codex"},
            "used_models": [["codex", "gpt-6-luna"]],
            "sort_key": sk1,
        },
        separators=(",", ":"),
    )
    conn.execute(
        "UPDATE entries SET doc = ?, arrays = X'' WHERE original_id = 's1'",
        (missing_fields_doc,),
    )
    # 2) Valid sort_key string and structurally valid payload, but id mismatches key.
    (doc2,) = conn.execute("SELECT doc FROM entries WHERE original_id = 's2'").fetchone()
    payload2 = json.loads(doc2)
    payload2["serialized"]["id"] = "other-session"
    conn.execute(
        "UPDATE entries SET doc = ? WHERE original_id = 's2'",
        (json.dumps(payload2, separators=(",", ":")),),
    )
    conn.commit()
    conn.close()

    loaded = cp.load(
        [k1, k2, k3],
        markers={k1: marker1, k2: marker2, k3: marker3},
        tz="UTC",
        pricing_fp="fp1",
    )
    assert set(loaded.keys()) == {k3}
    assert cp.skipped_row_counts["decode_error"] == 2


def test_preexisting_ai_usage_dir_outside_default_cache_preserves_mode(
    tmp_path: Path, monkeypatch
) -> None:
    app_cache = tmp_path / "app-cache" / "ai-usage"
    monkeypatch.setattr(entry_checkpoint, "default_cache_dir", lambda: app_cache)

    shared_dir = tmp_path / "shared" / "ai-usage"
    shared_dir.mkdir(parents=True)
    os.chmod(shared_dir, 0o750)

    s1, m1, sk1 = _make_serialized("s1")
    mk = ("t1", 1, 1)
    custom_cp = EntryCheckpoint(
        shared_dir / "custom-cp.sqlite3",
        db_identity=(str(tmp_path / "usage.db"), 1, 1),
        code_fingerprint="v1",
    )
    assert custom_cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o750

    new_parent = tmp_path / "fresh" / "ai-usage"
    new_cp = EntryCheckpoint(
        new_parent / "cp.sqlite3",
        db_identity=(str(tmp_path / "usage.db"), 1, 1),
        code_fingerprint="v1",
    )
    assert new_cp.publish({("codex", "s1"): (mk, "UTC", "fp", s1, m1, sk1)}, live_keys={"codex": {"s1"}}) is True
    assert stat.S_IMODE(new_parent.stat().st_mode) == 0o700


def test_refused_override_preserves_existing_lock_mode_and_fresh_lock_is_0600(tmp_path: Path) -> None:
    # 1) Pre-existing <override>.lock (0640) next to a refused foreign target keeps 0640.
    foreign_cp = tmp_path / "custom" / "foreign.sqlite3"
    foreign_cp.parent.mkdir(parents=True)
    _make_usage_db(foreign_cp)
    foreign_lock = Path(f"{foreign_cp}.lock")
    foreign_lock.write_bytes(b"")
    os.chmod(foreign_lock, 0o640)

    cp_foreign = EntryCheckpoint(foreign_cp, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    assert _load_and_publish(cp_foreign) is False
    assert stat.S_IMODE(foreign_lock.stat().st_mode) == 0o640

    # 2) Pre-existing <override>.lock (0640) next to an absent target with unrelated -wal sidecar keeps 0640.
    wal_cp = tmp_path / "custom" / "absent-with-wal.sqlite3"
    Path(f"{wal_cp}-wal").write_bytes(b"other-db-wal")
    wal_lock = Path(f"{wal_cp}.lock")
    wal_lock.write_bytes(b"")
    os.chmod(wal_lock, 0o640)

    cp_wal = EntryCheckpoint(wal_cp, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    assert _load_and_publish(cp_wal) is False
    assert not wal_cp.exists()
    assert stat.S_IMODE(wal_lock.stat().st_mode) == 0o640

    # 3) Freshly created lock file is 0600 even under a permissive/normal umask.
    old_umask = os.umask(0o022)
    try:
        fresh_cp = tmp_path / "fresh-override" / "cp.sqlite3"
        cp_fresh = EntryCheckpoint(fresh_cp, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
        assert _load_and_publish(cp_fresh) is True
        assert stat.S_IMODE(Path(f"{fresh_cp}.lock").stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_existing_lock_not_owned_by_current_user_is_refused_and_untouched(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    cp_path = tmp_path / "custom" / "cp.sqlite3"
    cp_path.parent.mkdir(parents=True)
    lock_path = Path(f"{cp_path}.lock")
    lock_path.write_bytes(b"")
    os.chmod(lock_path, 0o640)

    other_uid = lock_path.stat().st_uid + 1
    monkeypatch.setattr(os, "getuid", lambda: other_uid)

    cp = EntryCheckpoint(cp_path, db_identity=(str(tmp_path / "usage.db"), 1, 1), code_fingerprint="v1")
    with caplog.at_level(logging.WARNING, logger="src.entry_checkpoint"):
        assert _load_and_publish(cp) is False
    assert not cp_path.exists()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o640
    assert any("Refusing" in r.getMessage() for r in caplog.records)
