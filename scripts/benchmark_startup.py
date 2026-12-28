#!/usr/bin/env python3
"""Startup benchmark entry point and SQLite comparison helpers.

The benchmark opens its source database read-only and works on a temporary copy.
Run ``python scripts/benchmark_startup.py --help`` for options.
"""
from __future__ import annotations

import copy
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BILL = '/api/usage?tool=all&time_range=month&view=bill&include_window_bounds=false'
DETAILS = ('/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false'
           '&include_cost_breakdown=true&defer=comparison,session_groups')
MODEL_FIELDS = ('key', 'model', 'tool', 'provider', 'total_tokens', 'cached_input', 'call_count',
                'est_cost_cached_usd', 'estimated', 'token_source', 'unpriced', 'priced',
                'cost_available', 'tools')


def landing_from_summary(data: dict) -> dict:
    """Return the fields consumed by the meter, receipt and sparklines."""
    return {
        'models': [{key: row[key] for key in MODEL_FIELDS} for row in data['models']],
        'timeline': [{key: row[key] for key in ('date', 'total_tokens', 'cost_cached_usd', 'call_count')}
                     for row in data['timeline']],
        'timeline_by_model': {key: [{field: day[field] for field in ('total_tokens', 'cached_input')}
                                     for day in days]
                              for key, days in data['timeline_by_model'].items()},
        'model_index': {row['key']: data['model_index'][row['key']] for row in data['models']},
    }


def comparable_details(data: dict) -> dict:
    result = copy.deepcopy(data)
    for key in ('monthly_projection_usd', 'projected_30d_usd', 'window_start', 'window_end'):
        result['analytics'].pop(key, None)
    for key in ('last_checked_at', 'next_retry_at'):
        result.get('pricing', {}).get('__meta__', {}).pop(key, None)
    result.get('store', {}).pop('path', None)
    return result


def backup(source: Path, destination: Path) -> None:
    with closing(sqlite3.connect(source.expanduser().resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as reader:
        with closing(sqlite3.connect(destination)) as writer:
            reader.backup(writer)


def check_pair(old: dict, new: dict) -> None:
    for name in ('summary', 'landing_data', 'details_data'):
        if old[name] != new[name]:
            raise RuntimeError(f'Baseline and candidate differ in {name}. No timings reported.')


def select_correction(connection: sqlite3.Connection, start: datetime, end: datetime) -> int | None:
    """Find one ordinary event in the selected month, across all providers."""
    result = connection.execute(
        "SELECT id FROM token_events WHERE timestamp >= ? AND timestamp <= ? "
        "AND timestamp_missing = 0 AND input_tokens >= 0 AND total_tokens >= 0 ORDER BY id DESC LIMIT 1",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    return result[0] if result else None


def apply_correction(connection: sqlite3.Connection, event_id: int) -> None:
    connection.execute(
        "UPDATE token_events SET input_tokens=input_tokens+1, total_tokens=total_tokens+1 WHERE id=?",
        (event_id,),
    )


def main() -> int:
    """Run the native benchmark, with an optional explicit legacy baseline."""
    from scripts.benchmark_native import main as benchmark
    return benchmark()


if __name__ == '__main__':
    import sys
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
