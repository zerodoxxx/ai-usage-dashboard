"""End-to-end restart checkpoint integration tests."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.entry_checkpoint import EntryCheckpoint
from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import read_usage_session_markers, write_usage_sessions

REPO_ROOT = Path(__file__).resolve().parent.parent
ANCHOR = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
TZ_NAME = "UTC"


@pytest.fixture(autouse=True)
def _reset_caches():
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    yield
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()


def _u(inp: int, out: int = 20, cached: int = 5) -> TokenUsage:
    return TokenUsage(input_tokens=inp, cached_input_tokens=cached, output_tokens=out, total_tokens=inp + out)


def _seed_store(db_path: Path, anchor: datetime = ANCHOR) -> None:
    month_start = anchor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_mid = (month_start - timedelta(days=10)).replace(hour=14, minute=0, second=0, microsecond=0)
    old_horizon = anchor - timedelta(days=90)

    write_usage_sessions(
        "codex",
        [
            UsageSession(
                id="sess-luna",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Luna Session",
                created_at=anchor - timedelta(hours=3),
                activity_at=anchor - timedelta(hours=2),
                usage=_u(1_000, 100),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(hours=3),
                        model="gpt-6-luna",
                        usage=_u(400, 40),
                        event_id="luna-1",
                    ),
                    UsageEvent(
                        timestamp=anchor - timedelta(hours=2),
                        model="gpt-6-luna",
                        usage=_u(600, 60),
                        event_id="luna-2",
                    ),
                ],
                call_count=2,
            ),
            UsageSession(
                id="sess-sol",
                tool="codex",
                provider="codex",
                model="gpt-5.6-sol",
                title="Sol Session",
                created_at=anchor - timedelta(hours=5),
                activity_at=anchor - timedelta(hours=4),
                usage=_u(2_000, 200),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(hours=4),
                        model="gpt-5.6-sol",
                        usage=_u(2_000, 200),
                        event_id="sol-1",
                    ),
                ],
                call_count=1,
            ),
            UsageSession(
                id="sess-reported",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Reported Session",
                created_at=anchor - timedelta(days=1),
                activity_at=anchor - timedelta(days=1),
                usage=_u(1_500, 50),
                cost=CostEstimate(
                    cached_usd=1.25, uncached_usd=1.50, savings_usd=0.25, reported_usd=1.25, source="reported"
                ),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(days=1),
                        model="gpt-6-luna",
                        usage=_u(500, 10),
                        event_id="rep-1",
                    ),
                ],
                call_count=2,
            ),
            UsageSession(
                id="sess-prev",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Prev Month Session",
                created_at=prev_month_mid,
                activity_at=prev_month_mid,
                usage=_u(800, 30),
                events=[
                    UsageEvent(
                        timestamp=prev_month_mid,
                        model="gpt-6-luna",
                        usage=_u(800, 30),
                        event_id="prev-1",
                    ),
                ],
                call_count=1,
            ),
            UsageSession(
                id="sess-old",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Old Session",
                created_at=old_horizon,
                start_time=old_horizon,
                end_time=old_horizon,
                activity_at=old_horizon,
                usage=_u(1_200, 50),
                events=[
                    UsageEvent(
                        timestamp=old_horizon,
                        model="gpt-6-luna",
                        usage=_u(1_200, 50),
                        event_id="old-1",
                    ),
                ],
                call_count=1,
            ),
        ],
        db_path,
    )

    write_usage_sessions(
        "claude-code",
        [
            UsageSession(
                id="claude-heatmap",
                tool="claude-code",
                provider="claude",
                model="claude-sonnet-4-5",
                title="Claude Heatmap",
                created_at=anchor - timedelta(days=20),
                activity_at=anchor - timedelta(days=20),
                usage=_u(900, 40),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(days=20),
                        model="claude-sonnet-4-5",
                        usage=_u(900, 40),
                        event_id="cl-1",
                    ),
                ],
                call_count=1,
            ),
        ],
        db_path,
    )


def _write_pricing_cache(path: Path, *, sol_uncached: float = 4.0) -> None:
    index: dict[str, dict] = {
        "gpt-6-luna": {
            "litellm_provider": "openai",
            "uncached_input": 0.1,
            "cached_input": 0.01,
            "output": 0.5,
        },
        "gpt-5.6-sol": {
            "litellm_provider": "openai",
            "uncached_input": sol_uncached,
            "cached_input": sol_uncached * 0.1,
            "output": 20.0,
        },
        "claude-sonnet-4-5": {
            "litellm_provider": "anthropic",
            "uncached_input": 3.0,
            "cached_input": 0.3,
            "output": 15.0,
            "cache_creation": 3.75,
            "cache_write": 3.75,
            "cache_write_5m": 3.75,
            "cache_write_1h": 6.0,
        },
        "deepseek-v4-pro": {
            "litellm_provider": "deepseek",
            "uncached_input": 1.32,
            "cached_input": 0.044,
            "output": 3.96,
        },
    }
    for i in range(1, 19):
        index[f"dummy-openai-{i}"] = {
            "litellm_provider": "openai",
            "uncached_input": 1.0,
            "cached_input": 0.1,
            "output": 2.0,
        }
    payload = {
        "source": "litellm",
        "schema_version": 1,
        "source_url": "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "etag": '"test-etag"',
        "last_modified": None,
        "index": index,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def _run_subprocess_read(
    tmp_path: Path,
    *,
    db_path: Path,
    cp_path: Path,
    pricing_cache: Path,
    enabled: bool,
    tz_name: str = TZ_NAME,
    anchor: datetime = ANCHOR,
    flush: bool = True,
    also_read_all: bool = False,
    override_code_fp: str | None = None,
) -> dict:
    home = tmp_path / "sub-home"
    home.mkdir(exist_ok=True)
    script = """
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo
from src.parsers import aggregator
from src.parsers.store_source import StoreUsageSource
import src.pricing as pricing_module

def _offline(*_a, **_kw):
    raise OSError("offline in tests")
pricing_module.urlopen = _offline

anchor = datetime.fromisoformat(sys.argv[1])
tz_name = sys.argv[2]
flush = sys.argv[3] == "1"
also_all = sys.argv[4] == "1"
pricing_cache = sys.argv[5]
override_fp = sys.argv[6] or None

class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return anchor.astimezone(tz) if tz is not None else anchor.replace(tzinfo=None)

aggregator.datetime = Clock
if override_fp is not None:
    aggregator._CHECKPOINT_CODE_FINGERPRINT = override_fp

if pricing_cache:
    pricing_module.refresh_pricing(cache_path=pricing_cache)

fetched_ids = []
real = StoreUsageSource.extract_sessions_by_ids
def spy(self, stored_ids):
    fetched_ids.extend(stored_ids)
    return real(self, stored_ids)
StoreUsageSource.extract_sessions_by_ids = spy

bill = aggregator.get_tool_usage("all", time_range="month", defer=("heatmap", "comparison"))
full = aggregator.get_tool_usage("all", time_range="month", include_cost_breakdown=True)
if also_all:
    aggregator.get_tool_usage("all", time_range="all", include_cost_breakdown=True)
if flush:
    assert aggregator._flush_checkpoint_writer(timeout=5.0) is True

print(json.dumps({"bill": bill, "full": full, "fetched_ids": fetched_ids}, sort_keys=True))
"""
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["AI_USAGE_DB_PATH"] = str(db_path)
    env["AI_USAGE_ENTRY_CHECKPOINT_PATH"] = str(cp_path)
    env["AI_USAGE_PRICING_CACHE"] = str(pricing_cache)
    env["AI_USAGE_TIMEZONE"] = tz_name
    if enabled:
        env["AI_USAGE_ENTRY_CHECKPOINT"] = "1"
    else:
        env.pop("AI_USAGE_ENTRY_CHECKPOINT", None)

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            anchor.isoformat(),
            tz_name,
            "1" if flush else "0",
            "1" if also_read_all else "0",
            str(pricing_cache) if pricing_cache.exists() else "",
            override_code_fp or "",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _stored_id(db_path: Path, original_id: str) -> str:
    return next(
        stored for stored, original, _ in read_usage_session_markers("codex", db_path=db_path) if original == original_id
    )


def _checkpoint_rows(cp_path: Path) -> set[tuple[str, str]]:
    conn = sqlite3.connect(cp_path)
    try:
        return {(row[0], row[1]) for row in conn.execute("SELECT source_key, original_id FROM entries").fetchall()}
    finally:
        conn.close()


def test_flag_off_creates_no_checkpoint_and_identical_output(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    res1 = _run_subprocess_read(tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False)
    res2 = _run_subprocess_read(tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False)

    assert not cp_path.exists()
    assert json.dumps(res1["bill"], sort_keys=True) == json.dumps(res2["bill"], sort_keys=True)
    assert json.dumps(res1["full"], sort_keys=True) == json.dumps(res2["full"], sort_keys=True)


def test_cold_restart_hits_checkpoint_with_zero_fetches_and_byte_identical_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    baseline = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    first = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True, also_read_all=True
    )
    assert cp_path.is_file()
    assert len(first["fetched_ids"]) > 0

    second = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    assert second["fetched_ids"] == []
    assert json.dumps(second["bill"], sort_keys=True) == json.dumps(baseline["bill"], sort_keys=True)
    assert json.dumps(second["full"], sort_keys=True) == json.dumps(baseline["full"], sort_keys=True)


def test_edited_deleted_backfilled_and_new_sessions_parity_and_pruning(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    # Warm checkpoint including all sessions (so sess-old is in checkpoint too).
    _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True, also_read_all=True
    )

    # 1. Edited session: only edited session re-fetched
    write_usage_sessions(
        "codex",
        [
            UsageSession(
                id="sess-luna",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Luna Edited",
                created_at=ANCHOR - timedelta(hours=3),
                activity_at=ANCHOR - timedelta(minutes=30),
                usage=_u(9_000, 900),
                events=[
                    UsageEvent(
                        timestamp=ANCHOR - timedelta(minutes=30),
                        model="gpt-6-luna",
                        usage=_u(9_000, 900),
                        event_id="luna-edit-1",
                    ),
                ],
                call_count=1,
            ),
        ],
        db_path,
    )
    edited_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    edited_no = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert edited_cp["fetched_ids"] == [_stored_id(db_path, "sess-luna")]
    assert json.dumps(edited_cp["bill"], sort_keys=True) == json.dumps(edited_no["bill"], sort_keys=True)
    assert json.dumps(edited_cp["full"], sort_keys=True) == json.dumps(edited_no["full"], sort_keys=True)

    # 2. Deleted session: parity holds and row is pruned after publish
    gone_id = _stored_id(db_path, "sess-reported")
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM token_events WHERE provider = 'codex' AND session_id = ?", (gone_id,))
        conn.execute("DELETE FROM sessions WHERE provider = 'codex' AND session_id = ?", (gone_id,))
        conn.commit()
    deleted_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    deleted_no = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert deleted_cp["fetched_ids"] == []
    assert ("codex", "sess-reported") not in _checkpoint_rows(cp_path)
    assert json.dumps(deleted_cp["bill"], sort_keys=True) == json.dumps(deleted_no["bill"], sort_keys=True)
    assert json.dumps(deleted_cp["full"], sort_keys=True) == json.dumps(deleted_no["full"], sort_keys=True)

    # 3. Old session backfilled with a new in-month event
    old_horizon = ANCHOR - timedelta(days=90)
    write_usage_sessions(
        "codex",
        [
            UsageSession(
                id="sess-old",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Old Backfilled",
                created_at=old_horizon,
                start_time=old_horizon,
                end_time=ANCHOR - timedelta(hours=1),
                activity_at=ANCHOR - timedelta(hours=1),
                usage=_u(2_200, 150),
                events=[
                    UsageEvent(
                        timestamp=old_horizon,
                        model="gpt-6-luna",
                        usage=_u(1_200, 50),
                        event_id="old-1",
                    ),
                    UsageEvent(
                        timestamp=ANCHOR - timedelta(hours=1),
                        model="gpt-6-luna",
                        usage=_u(1_000, 100),
                        event_id="old-backfill-in-month",
                    ),
                ],
                call_count=2,
            ),
        ],
        db_path,
    )
    backfilled_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    backfilled_no = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert backfilled_cp["fetched_ids"] == [_stored_id(db_path, "sess-old")]
    assert json.dumps(backfilled_cp["bill"], sort_keys=True) == json.dumps(backfilled_no["bill"], sort_keys=True)
    assert json.dumps(backfilled_cp["full"], sort_keys=True) == json.dumps(backfilled_no["full"], sort_keys=True)

    # 4. New session added
    write_usage_sessions(
        "codex",
        [
            UsageSession(
                id="sess-new",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="New Session",
                created_at=ANCHOR - timedelta(minutes=10),
                activity_at=ANCHOR - timedelta(minutes=10),
                usage=_u(500, 25),
                events=[
                    UsageEvent(
                        timestamp=ANCHOR - timedelta(minutes=10),
                        model="gpt-6-luna",
                        usage=_u(500, 25),
                        event_id="new-1",
                    ),
                ],
                call_count=1,
            ),
        ],
        db_path,
    )
    new_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    new_no = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert new_cp["fetched_ids"] == [_stored_id(db_path, "sess-new")]
    assert json.dumps(new_cp["bill"], sort_keys=True) == json.dumps(new_no["bill"], sort_keys=True)
    assert json.dumps(new_cp["full"], sort_keys=True) == json.dumps(new_no["full"], sort_keys=True)


def test_pricing_change_reprices_only_affected_model_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache, sol_uncached=4.0)

    before_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )

    # Change ONLY gpt-5.6-sol rate; gpt-6-luna and claude-sonnet-4-5 remain identical.
    _write_pricing_cache(pricing_cache, sol_uncached=12.0)

    shifted_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    shifted_no = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert shifted_cp["fetched_ids"] == [_stored_id(db_path, "sess-sol")]
    assert shifted_cp["full"]["summary"]["cost_cached_usd"] > before_cp["full"]["summary"]["cost_cached_usd"]
    assert json.dumps(shifted_cp["bill"], sort_keys=True) == json.dumps(shifted_no["bill"], sort_keys=True)
    assert json.dumps(shifted_cp["full"], sort_keys=True) == json.dumps(shifted_no["full"], sort_keys=True)


def test_timezone_change_and_code_fingerprint_change_all_miss_with_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True, tz_name="UTC"
    )

    # Timezone change -> all in-window sessions miss and match no-checkpoint baseline
    tz_cp = _run_subprocess_read(
        tmp_path,
        db_path=db_path,
        cp_path=cp_path,
        pricing_cache=pricing_cache,
        enabled=True,
        tz_name="America/New_York",
    )
    tz_no = _run_subprocess_read(
        tmp_path,
        db_path=db_path,
        cp_path=cp_path,
        pricing_cache=pricing_cache,
        enabled=False,
        tz_name="America/New_York",
    )
    assert set(tz_cp["fetched_ids"]) == set(tz_no["fetched_ids"])
    assert json.dumps(tz_cp["bill"], sort_keys=True) == json.dumps(tz_no["bill"], sort_keys=True)
    assert json.dumps(tz_cp["full"], sort_keys=True) == json.dumps(tz_no["full"], sort_keys=True)

    # Code fingerprint change -> all miss and match no-checkpoint baseline
    code_cp = _run_subprocess_read(
        tmp_path,
        db_path=db_path,
        cp_path=cp_path,
        pricing_cache=pricing_cache,
        enabled=True,
        tz_name="America/New_York",
        override_code_fp="simulated-new-code-fp",
    )
    assert set(code_cp["fetched_ids"]) == set(tz_no["fetched_ids"])
    assert json.dumps(code_cp["bill"], sort_keys=True) == json.dumps(tz_no["bill"], sort_keys=True)
    assert json.dumps(code_cp["full"], sort_keys=True) == json.dumps(tz_no["full"], sort_keys=True)


def test_corrupt_checkpoint_file_falls_back_silently_with_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    # Garbage is only quarantined inside our own cache dir (subprocess HOME = sub-home).
    cp_path = tmp_path / "sub-home" / "Library" / "Caches" / "ai-usage" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    cp_path.parent.mkdir(parents=True, exist_ok=True)
    cp_path.write_bytes(b"corrupted-not-sqlite-checkpoint-payload" * 20)

    corrupt_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    baseline = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert json.dumps(corrupt_cp["bill"], sort_keys=True) == json.dumps(baseline["bill"], sort_keys=True)
    assert json.dumps(corrupt_cp["full"], sort_keys=True) == json.dumps(baseline["full"], sort_keys=True)

    # Corrupt file was quarantined and rebuilt cleanly on publish, so next restart hits!
    recovered = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    assert recovered["fetched_ids"] == []


def test_concurrent_publish_from_two_processes_remains_loadable_with_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    home = tmp_path / "sub-home"
    home.mkdir(exist_ok=True)
    worker = """
import sys
from datetime import datetime
from src.parsers import aggregator
from src.pricing import refresh_pricing

anchor = datetime.fromisoformat(sys.argv[1])
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return anchor.astimezone(tz) if tz is not None else anchor.replace(tzinfo=None)
aggregator.datetime = Clock
refresh_pricing(cache_path=sys.argv[2])
aggregator.get_tool_usage("all", time_range="month", include_cost_breakdown=True)
aggregator._flush_checkpoint_writer(timeout=5.0)
"""
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["AI_USAGE_DB_PATH"] = str(db_path)
    env["AI_USAGE_ENTRY_CHECKPOINT_PATH"] = str(cp_path)
    env["AI_USAGE_PRICING_CACHE"] = str(pricing_cache)
    env["AI_USAGE_TIMEZONE"] = TZ_NAME
    env["AI_USAGE_ENTRY_CHECKPOINT"] = "1"

    p1 = subprocess.Popen([sys.executable, "-c", worker, ANCHOR.isoformat(), str(pricing_cache)], cwd=str(REPO_ROOT), env=env)
    p2 = subprocess.Popen([sys.executable, "-c", worker, ANCHOR.isoformat(), str(pricing_cache)], cwd=str(REPO_ROOT), env=env)
    assert p1.wait(timeout=20) == 0
    assert p2.wait(timeout=20) == 0

    conn = sqlite3.connect(cp_path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()

    after = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    baseline = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=False
    )
    assert json.dumps(after["bill"], sort_keys=True) == json.dumps(baseline["bill"], sort_keys=True)
    assert json.dumps(after["full"], sort_keys=True) == json.dumps(baseline["full"], sort_keys=True)


def test_version_bump_after_checkpoint_load_settles_without_mixed_contexts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.parsers.store_source import StoreUsageSource, codex_store_source
    from src.pricing import PRICING_CATALOG

    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    # First populate checkpoint with sess-luna only (leave sess-sol missing by deleting & re-adding, or just load sess-luna).
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT_PATH", str(cp_path))
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "1")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", TZ_NAME)
    monkeypatch.setattr(PRICING_CATALOG, "_entries", dict(PRICING_CATALOG._entries))

    # Populate checkpoint with sess-luna (using initial pricing).
    _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=cp_path, pricing_cache=pricing_cache, enabled=True
    )
    # Remove sess-sol from checkpoint so sess-luna hits checkpoint and sess-sol is stale.
    conn = sqlite3.connect(cp_path)
    conn.execute("DELETE FROM entries WHERE original_id = 'sess-sol'")
    conn.commit()
    conn.close()

    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()

    # When sess-sol is fetched in price_chunk, bump PRICING_CATALOG for gpt-6-luna!
    real_fetch = StoreUsageSource.extract_sessions_by_ids
    bumped = False

    def spy_and_bump(self, stored_ids):
        nonlocal bumped
        res = real_fetch(self, stored_ids)
        if not bumped and any("sess-sol" in sid for sid in stored_ids):
            bumped = True
            PRICING_CATALOG.register("codex", "gpt-6-luna", {"uncached_input": 5.0, "cached_input": 0.5, "output": 25.0})
        return res

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy_and_bump)
    source = codex_store_source(db_path)
    result = aggregator._read_priced_sessions_incremental([source])
    assert bumped is True
    assert result is not None
    # Every entry in _SESSION_ENTRY_CACHE must share the final settled context (no mixed contexts).
    ctxs = {entry.ctx for entry in aggregator._SESSION_ENTRY_CACHE.values()}
    assert len(ctxs) == 1
    assert next(iter(ctxs)) == aggregator._session_entry_context()
    assert aggregator._flush_checkpoint_writer(timeout=5.0) is True


def test_multi_db_sources_skip_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.parsers.store_source import claude_store_source, codex_store_source

    db1 = tmp_path / "db1.db"
    db2 = tmp_path / "db2.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    _seed_store(db1)
    _seed_store(db2)

    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "1")
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT_PATH", str(cp_path))
    monkeypatch.setenv("AI_USAGE_TIMEZONE", TZ_NAME)

    s1 = codex_store_source(db1)
    s2 = claude_store_source(db2)
    res = aggregator._read_priced_sessions_incremental([s1, s2])
    assert res is not None
    assert aggregator._flush_checkpoint_writer(timeout=5.0) is True
    assert not cp_path.exists()


def test_unwritable_checkpoint_path_falls_back_without_exception(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    pricing_cache = tmp_path / "pricing.json"
    _seed_store(db_path)
    _write_pricing_cache(pricing_cache)

    # Point AI_USAGE_ENTRY_CHECKPOINT_PATH at a directory (cannot be opened/replaced as a file).
    bad_cp_path = tmp_path / "not-a-file-dir"
    bad_cp_path.mkdir(parents=True, exist_ok=True)
    (bad_cp_path / "keep").write_text("x", encoding="utf-8")

    with_bad_cp = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=bad_cp_path, pricing_cache=pricing_cache, enabled=True
    )
    baseline = _run_subprocess_read(
        tmp_path, db_path=db_path, cp_path=tmp_path / "unused.sqlite3", pricing_cache=pricing_cache, enabled=False
    )
    assert json.dumps(with_bad_cp["bill"], sort_keys=True) == json.dumps(baseline["bill"], sort_keys=True)
    assert json.dumps(with_bad_cp["full"], sort_keys=True) == json.dumps(baseline["full"], sort_keys=True)


def test_frozen_stdlib_clock_with_real_data_shape_round_trips_zero_fetches(tmp_path: Path) -> None:
    """Reproduce real-data session shapes + stdlib datetime monkeypatch before lazy codec import."""
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    pricing_cache = tmp_path / "pricing.json"
    _write_pricing_cache(pricing_cache)

    anchor = datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc)
    month_start = anchor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prior_month = month_start - timedelta(days=5)
    fake_hash = "0" * 64

    write_usage_sessions(
        "codex",
        [
            UsageSession(
                id="realshape-inmonth",
                tool="codex",
                provider="codex",
                model="gpt-6-luna",
                title="Synthetic Real Shape In-Month",
                created_at=anchor - timedelta(hours=4),
                start_time=anchor - timedelta(hours=4),
                end_time=anchor - timedelta(hours=3),
                activity_at=anchor - timedelta(hours=3),
                reasoning_effort="high",
                usage=TokenUsage(
                    input_tokens=1_500,
                    cached_input_tokens=500,
                    output_tokens=200,
                    reasoning_output_tokens=50,
                    total_tokens=1_700,
                ),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(hours=4),
                        model="gpt-6-luna",
                        usage=TokenUsage(
                            input_tokens=1_500,
                            cached_input_tokens=500,
                            output_tokens=200,
                            reasoning_output_tokens=50,
                            total_tokens=1_700,
                        ),
                        event_id="rs-1",
                        metadata={"call_count": 1, "tps_trustworthy": True, "tps_duration_seconds": 2.5, "tps_output_tokens": 200},
                    ),
                ],
                call_count=1,
                metadata={
                    "capture_ctime_ns": 1_700_000_000_000_000_000,
                    "capture_mtime_ns": 1_700_000_000_000_000_123,
                    "capture_size": 4096,
                    "capture_source_hash": fake_hash,
                    "capture_sources": {
                        fake_hash: {
                            "capture_ctime_ns": 1_700_000_000_000_000_000,
                            "capture_mtime_ns": 1_700_000_000_000_000_123,
                            "capture_size": 4096,
                        }
                    },
                    "capture_quality": "exact",
                    "t3_capture_fingerprint": "fp-synthetic-1",
                    "token_origin": "session_log",
                    "token_source": "reported",
                    "estimated": False,
                },
            ),
            UsageSession(
                id="realshape-prior",
                tool="codex",
                provider="codex",
                model="gpt-5.6-sol",
                title="Synthetic Real Shape Prior Month",
                created_at=prior_month,
                start_time=None,
                end_time=None,
                activity_at=None,
                reasoning_effort=None,
                usage=TokenUsage(input_tokens=800, cached_input_tokens=100, output_tokens=80, total_tokens=880),
                cost=CostEstimate(
                    cached_usd=0.05, uncached_usd=0.08, savings_usd=0.03, reported_usd=0.05, source="reported"
                ),
                events=[
                    UsageEvent(
                        timestamp=prior_month,
                        model="gpt-5.6-sol",
                        usage=TokenUsage(input_tokens=800, cached_input_tokens=100, output_tokens=80, total_tokens=880),
                        event_id="rs-2",
                    ),
                ],
                call_count=1,
                metadata={"estimated": False, "token_source": "reported"},
            ),
        ],
        db_path,
    )

    write_usage_sessions(
        "claude-code",
        [
            UsageSession(
                id="realshape-claude",
                tool="claude-code",
                provider="claude",
                model="claude-sonnet-4-5",
                title="Synthetic Claude Cache Write",
                created_at=anchor - timedelta(days=2),
                start_time=anchor - timedelta(days=2),
                end_time=anchor - timedelta(days=2),
                activity_at=anchor - timedelta(days=2),
                usage=TokenUsage(
                    input_tokens=600,
                    cached_input_tokens=100,
                    cache_write_tokens=50,
                    cache_write_5m_tokens=50,
                    output_tokens=40,
                    total_tokens=690,
                ),
                events=[
                    UsageEvent(
                        timestamp=anchor - timedelta(days=2),
                        model="claude-sonnet-4-5",
                        usage=TokenUsage(
                            input_tokens=600,
                            cached_input_tokens=100,
                            cache_write_tokens=50,
                            cache_write_5m_tokens=50,
                            output_tokens=40,
                            total_tokens=690,
                        ),
                        event_id="rs-cl-1",
                    ),
                ],
                call_count=1,
                metadata={"estimated": False, "token_source": "reported", "capture_quality": "exact"},
            ),
        ],
        db_path,
    )

    def _run_with_stdlib_frozen_clock(*, enabled: bool, flush: bool) -> dict:
        home = tmp_path / "frozen-home"
        home.mkdir(exist_ok=True)
        script = """
import datetime as dtm
import importlib
import json
import sys
from zoneinfo import ZoneInfo

agg = importlib.import_module("src.parsers.aggregator")
store_source = importlib.import_module("src.parsers.store_source")
import src.pricing as pricing_module

def _offline(*_a, **_kw):
    raise OSError("offline in tests")
pricing_module.urlopen = _offline

frozen = dtm.datetime.fromisoformat(sys.argv[1]).astimezone(ZoneInfo(sys.argv[2]))
real = dtm.datetime

class _Meta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, real)
    def __subclasscheck__(cls, sub):
        return issubclass(sub, real)

class FrozenDatetime(real, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return frozen.astimezone().replace(tzinfo=None)
        return frozen.astimezone(tz)

for name, mod in list(sys.modules.items()):
    if name == "src" or name.startswith("src."):
        if getattr(mod, "datetime", None) is real:
            mod.datetime = FrozenDatetime
dtm.datetime = FrozenDatetime

pricing_module.refresh_pricing(cache_path=sys.argv[3])

fetched_ids = []
orig = store_source.StoreUsageSource.extract_sessions_by_ids
def spy(self, stored_ids):
    fetched_ids.extend(stored_ids)
    return orig(self, stored_ids)
store_source.StoreUsageSource.extract_sessions_by_ids = spy

bill = agg.get_tool_usage("all", time_range="month", include_sessions=False, include_cost_breakdown=True, defer=("heatmap", "comparison"))
stage2 = agg.get_tool_usage("all", time_range="month", include_sessions=False, include_cost_breakdown=True, defer=("comparison",))
full = agg.get_tool_usage("all", time_range="month", include_sessions=False, include_cost_breakdown=True, defer=())
if sys.argv[4] == "1":
    assert agg._flush_checkpoint_writer(timeout=5.0) is True
print(json.dumps({"bill": bill, "stage2": stage2, "full": full, "fetched_ids": fetched_ids}, sort_keys=True))
"""
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["AI_USAGE_DB_PATH"] = str(db_path)
        env["AI_USAGE_ENTRY_CHECKPOINT_PATH"] = str(cp_path)
        env["AI_USAGE_PRICING_CACHE"] = str(pricing_cache)
        env["AI_USAGE_TIMEZONE"] = "America/New_York"
        if enabled:
            env["AI_USAGE_ENTRY_CHECKPOINT"] = "1"
        else:
            env.pop("AI_USAGE_ENTRY_CHECKPOINT", None)

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                anchor.isoformat(),
                "America/New_York",
                str(pricing_cache),
                "1" if flush else "0",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    baseline = _run_with_stdlib_frozen_clock(enabled=False, flush=False)
    prime = _run_with_stdlib_frozen_clock(enabled=True, flush=True)
    assert len(prime["fetched_ids"]) == 3
    assert len(_checkpoint_rows(cp_path)) == 3

    restarted = _run_with_stdlib_frozen_clock(enabled=True, flush=False)
    assert restarted["fetched_ids"] == []
    assert json.dumps(restarted["bill"], sort_keys=True) == json.dumps(baseline["bill"], sort_keys=True)
    assert json.dumps(restarted["stage2"], sort_keys=True) == json.dumps(baseline["stage2"], sort_keys=True)
    assert json.dumps(restarted["full"], sort_keys=True) == json.dumps(baseline["full"], sort_keys=True)


def _enable_inprocess_checkpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "usage.db"
    cp_path = tmp_path / "cp" / "entry-checkpoint.sqlite3"
    _seed_store(db_path)
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db_path))
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT_PATH", str(cp_path))
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "1")
    monkeypatch.setenv("AI_USAGE_TIMEZONE", TZ_NAME)
    monkeypatch.setenv("AI_USAGE_PRICING_CACHE", str(tmp_path / "no-pricing.json"))
    monkeypatch.setattr(aggregator, "_CHECKPOINT_DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(aggregator, "_CHECKPOINT_MAX_DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setattr(aggregator, "_CHECKPOINT_RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(aggregator, "_CHECKPOINT_RETRY_MAX_SECONDS", 0.05)
    return db_path, cp_path


def _wait_for_rows(cp_path: Path, timeout: float = 5.0) -> set[tuple[str, str]]:
    import time as _time

    deadline = _time.monotonic() + timeout
    rows: set[tuple[str, str]] = set()
    while _time.monotonic() < deadline:
        aggregator._flush_checkpoint_writer(timeout=0.5)
        if cp_path.is_file():
            try:
                rows = _checkpoint_rows(cp_path)
            except sqlite3.Error:
                rows = set()
            if rows:
                return rows
        _time.sleep(0.02)
    return rows


def test_failed_publish_is_retried_and_eventually_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db_path, cp_path = _enable_inprocess_checkpoint(monkeypatch, tmp_path)
    real_publish = EntryCheckpoint.publish
    attempts: list[int] = []

    def flaky_publish(self, upserts, live_keys):
        attempts.append(len(upserts))
        if len(attempts) == 1:
            return False  # e.g. flock timeout / SQLITE_BUSY
        return real_publish(self, upserts, live_keys)

    monkeypatch.setattr(EntryCheckpoint, "publish", flaky_publish)
    aggregator.get_tool_usage("codex", time_range="month", defer=("heatmap", "comparison"), now=ANCHOR)
    rows = _wait_for_rows(cp_path)

    assert len(attempts) >= 2
    assert {original for _source, original in rows} >= {"sess-luna", "sess-sol"}
    # Warm cache hits after the failure must not be needed to heal it.
    aggregator._flush_checkpoint_writer(timeout=2.0)
    assert not aggregator._CHECKPOINT_PENDING


def test_publish_retries_are_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db_path, _cp_path = _enable_inprocess_checkpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(aggregator, "_CHECKPOINT_MAX_RETRIES", 3)
    attempts: list[int] = []

    def always_fail(self, upserts, live_keys):
        attempts.append(1)
        return False

    monkeypatch.setattr(EntryCheckpoint, "publish", always_fail)
    aggregator.get_tool_usage("codex", time_range="month", defer=("heatmap", "comparison"), now=ANCHOR)
    import time as _time

    deadline = _time.monotonic() + 5.0
    while _time.monotonic() < deadline and (aggregator._CHECKPOINT_PENDING or aggregator._CHECKPOINT_IN_FLIGHT):
        aggregator._flush_checkpoint_writer(timeout=0.2)
        _time.sleep(0.02)
    assert not aggregator._CHECKPOINT_PENDING
    assert len(attempts) == 1 + 3


def test_catalog_update_between_pricing_and_fingerprint_never_persists_stale_rates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.pricing import PRICING_CATALOG

    _db_path, cp_path = _enable_inprocess_checkpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(PRICING_CATALOG, "_entries", dict(PRICING_CATALOG._entries))
    models = ("gpt-6-luna", "gpt-5.6-sol")

    def rate(unit: float) -> None:
        for model in models:
            PRICING_CATALOG.register(
                "codex", model, {"uncached_input": unit, "cached_input": unit / 10, "output": unit * 5}
            )

    def bill() -> float:
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        return aggregator.get_tool_usage(
            "codex", time_range="month", defer=("heatmap", "comparison"), now=ANCHOR
        )["summary"]["cost_cached_usd"]

    rate(1.0)
    real_fingerprint = aggregator.entry_pricing_fingerprint
    bumped = False
    real_enqueue = aggregator._maybe_enqueue_checkpoint_publish
    enqueue_contexts: list[tuple[set, tuple]] = []

    def spying_enqueue(checkpoint, upserts, live_keys):
        cached = {entry.ctx for entry in aggregator._SESSION_ENTRY_CACHE.values()}
        enqueue_contexts.append((cached, aggregator._session_entry_context()))
        return real_enqueue(checkpoint, upserts, live_keys)

    monkeypatch.setattr(aggregator, "_maybe_enqueue_checkpoint_publish", spying_enqueue)

    def fingerprint_after_catalog_update(*args, **kwargs):
        nonlocal bumped
        if not bumped:
            bumped = True
            rate(2.0)  # catalog moves after the entries were priced at the old rates
        return real_fingerprint(*args, **kwargs)

    monkeypatch.setattr(aggregator, "entry_pricing_fingerprint", fingerprint_after_catalog_update)
    bill()
    monkeypatch.setattr(aggregator, "entry_pricing_fingerprint", real_fingerprint)
    assert bumped is True
    aggregator._flush_checkpoint_writer(timeout=5.0)

    restarted = bill()  # fresh process caches, checkpoint (if any) is consulted
    aggregator._flush_checkpoint_writer(timeout=5.0)
    assert enqueue_contexts
    # Entries priced under a superseded catalog state must never be published.
    for cached, current in enqueue_contexts:
        assert cached == {current}
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "0")
    reference = bill()
    assert restarted == pytest.approx(reference)


def test_dst_fall_back_hour_checkpoint_output_equals_cold_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zoneinfo import ZoneInfo

    _db_path, cp_path = _enable_inprocess_checkpoint(monkeypatch, tmp_path)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "America/New_York")
    zone = ZoneInfo("America/New_York")
    actual_now = datetime(2026, 11, 1, 1, 50, fold=0, tzinfo=zone)
    second_pass_event = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=zone)  # after "now" in real time
    write_usage_sessions("codex", [UsageSession(
        id="second-0130", tool="codex", provider="codex", model="gpt-5",
        created_at=second_pass_event,
        usage=_u(250, 0, 0),
        events=[UsageEvent(timestamp=second_pass_event, usage=_u(250, 0, 0), model="gpt-5")],
        call_count=1,
    )], _db_path)

    def bill() -> int:
        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        return aggregator.get_tool_usage(
            "codex", time_range="month", defer=("comparison", "heatmap"), now=actual_now
        )["summary"]["total_tokens"]

    cold = bill()
    assert aggregator._flush_checkpoint_writer(timeout=5.0)
    assert cp_path.is_file()
    from_checkpoint = bill()
    monkeypatch.setenv("AI_USAGE_ENTRY_CHECKPOINT", "0")
    reference = bill()
    assert cold == reference
    assert from_checkpoint == reference


def test_code_fingerprint_lists_only_existing_files_and_covers_semantic_modules() -> None:
    listed = set(aggregator._CHECKPOINT_CODE_FILES)
    missing = [rel for rel in listed if not (REPO_ROOT / rel).is_file()]
    assert missing == []
    assert {
        "src/parsers/contracts.py",
        "src/parsers/source_registry.py",
        "src/timezones.py",
    } <= listed
