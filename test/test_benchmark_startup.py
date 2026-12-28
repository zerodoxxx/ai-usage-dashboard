"""Deterministic checks for benchmark comparison and copied-store corrections."""
from __future__ import annotations

import copy
import sqlite3
from datetime import datetime, timezone

import pytest

from scripts.benchmark_startup import apply_correction, check_pair, comparable_details, landing_from_summary, select_correction


def test_landing_projection_retains_receipt_and_sparkline_inputs():
    model = {'key': 'claude|sonnet', 'model': 'sonnet', 'tool': 'claude-code', 'provider': 'claude',
             'total_tokens': 12, 'cached_input': 4, 'call_count': 1, 'est_cost_cached_usd': 0.1,
             'estimated': False, 'token_source': 'reported', 'unpriced': False, 'priced': True,
             'cost_available': True, 'tools': [], 'ttft_median_seconds': 2}
    summary = {'models': [model], 'timeline': [{'date': '2026-12-01', 'total_tokens': 12,
                                                'cost_cached_usd': 0.1, 'call_count': 1, 'output': 8}],
               'timeline_by_model': {'claude|sonnet': [{'total_tokens': 12, 'cached_input': 4, 'call_count': 1}]},
               'model_index': {'claude|sonnet': {'model': 'sonnet', 'tool': 'claude-code'}}}
    result = landing_from_summary(summary)
    assert result['models'][0] == {key: value for key, value in model.items() if key != 'ttft_median_seconds'}
    assert result['timeline'] == [{'date': '2026-12-01', 'total_tokens': 12, 'cost_cached_usd': 0.1, 'call_count': 1}]
    assert result['timeline_by_model'] == {'claude|sonnet': [{'total_tokens': 12, 'cached_input': 4}]}
    assert result['model_index'] == summary['model_index']


def test_parity_checks_ignore_clock_fields_but_detect_changed_values():
    data = {'analytics': {'monthly_projection_usd': 1.0, 'window_end': 'one', 'active_days': 5},
            'pricing': {'__meta__': {'last_checked_at': 'one', 'source': 'cached'}},
            'store': {'path': '/tmp/source', 'readable': True}}
    later = copy.deepcopy(data)
    later['analytics'].update(monthly_projection_usd=2.0, window_end='two')
    later['pricing']['__meta__']['last_checked_at'] = 'two'
    later['store']['path'] = '/tmp/other'
    assert comparable_details(data) == comparable_details(later)
    left = {'summary': {'cost': 3}, 'landing_data': {'models': []}, 'details_data': comparable_details(data)}
    right = copy.deepcopy(left)
    check_pair(left, right)
    right['summary']['cost'] = 4
    with pytest.raises(RuntimeError, match='summary'):
        check_pair(left, right)
    right = copy.deepcopy(left)
    right['landing_data']['models'].append({'model': 'changed'})
    with pytest.raises(RuntimeError, match='landing_data'):
        check_pair(left, right)


def test_correction_accepts_any_provider_and_only_changes_selected_event():
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE token_events (id INTEGER PRIMARY KEY, provider TEXT, timestamp TEXT, '
                   'timestamp_missing INTEGER, input_tokens INTEGER, total_tokens INTEGER)')
        db.executemany('INSERT INTO token_events VALUES (?, ?, ?, ?, ?, ?)', [
            (1, 'claude-code', '2026-12-02T00:00:00+00:00', 0, 3, 5),
            (2, 'antigravity', '2026-12-03T00:00:00+00:00', 0, 5, 8),
            (3, 'codex', '2027-01-02T00:00:00+00:00', 0, 7, 11),
            (4, 'codex', '2026-12-04T00:00:00+00:00', 1, 7, 11),
        ])
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        end = datetime(2026, 12, 31, tzinfo=timezone.utc)
        selected = select_correction(db, start, end)
        assert selected == 2
        apply_correction(db, selected)
        assert db.execute('SELECT id, input_tokens, total_tokens FROM token_events ORDER BY id').fetchall() == [
            (1, 3, 5), (2, 6, 9), (3, 7, 11), (4, 7, 11),
        ]


def native_benchmark_store(tmp_path):
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    db = tmp_path / 'usage.db'
    with sqlite3.connect(db) as conn:
        conn.executescript((root / 'native/writer/schema.sql').read_text())
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""INSERT INTO sessions
            (session_id, timestamp, date, model, provider, cache_write_mode,
             input_tokens, output_tokens, total_tokens, call_count, updated_at, activity_at)
             VALUES ('codex:test', ?, ?, 'gpt-5.5', 'codex', 'additive', 100, 20, 120, 1, ?, ?)""",
            (now, now[:10], now, now))
        conn.execute("""INSERT INTO token_events
            (session_id, step_index, timestamp, model, provider, cache_write_mode,
             input_tokens, output_tokens, total_tokens, event_id)
             VALUES ('codex:test', 0, ?, 'gpt-5.5', 'codex', 'additive', 100, 20, 120, 'resp_test')""",
            (now,))
    return db


def test_native_benchmark_runs_without_a_python_backend(tmp_path):
    """The normal mode exercises a private copy through the Rust HTTP boundary."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    binary = Path(os.environ.get('AI_USAGE_TEST_BINARY', root / 'target/release/ai-usage-dashboard')).resolve()
    assert binary.is_file(), 'build the native binary before running this test'
    db = native_benchmark_store(tmp_path)
    before = db.read_bytes()
    result = subprocess.run(
        [sys.executable, str(root / 'scripts/benchmark_native.py'), '--db', str(db),
         '--binary', str(binary), '--pairs', '1'],
        cwd=tmp_path, env={**os.environ, 'AI_USAGE_TIMEZONE': 'UTC'}, capture_output=True, text=True, timeout=80,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'candidate' in result.stdout and 'corrected' in result.stdout
    assert db.read_bytes() == before


def test_benchmark_baseline_must_be_explicit(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, str(root / 'scripts/benchmark_native.py'), '--baseline-dir', str(tmp_path)],
        env={**os.environ}, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert 'baseline' in result.stderr.lower()



def test_explicit_legacy_baseline_runs_from_its_directory(tmp_path):
    """Run two real HTTP processes using a synthetic baseline executable."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    binary = Path(os.environ.get('AI_USAGE_TEST_BINARY', root / 'target/release/ai-usage-dashboard')).resolve()
    db = native_benchmark_store(tmp_path)
    before = db.read_bytes()
    baseline = tmp_path / 'explicit-baseline'
    (baseline / 'src').mkdir(parents=True)
    (baseline / 'src/app.py').touch()
    (baseline / 'run.py').write_text(
        "import os, sys\nos.execv(" + repr(str(binary)) + ", [" + repr(str(binary)) +
        ", *sys.argv[1:]])\n", encoding='utf-8',
    )
    result = subprocess.run(
        [sys.executable, str(root / 'scripts/benchmark_native.py'), '--db', str(db),
         '--binary', str(binary), '--baseline-dir', str(baseline), '--pairs', '1'],
        cwd=tmp_path, env={**os.environ, 'AI_USAGE_TIMEZONE': 'UTC'}, capture_output=True, text=True, timeout=80,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'cumulative mismatches: 0' in result.stdout
    assert '(Python / candidate)' in result.stdout
    assert db.read_bytes() == before
