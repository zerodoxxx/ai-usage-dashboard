#!/usr/bin/env python3
"""Compare dashboard startup with a Git revision using isolated copies of local data.

Run from the checkout with ``.venv/bin/python scripts/benchmark_startup.py
--baseline origin/main --pairs 7``. A SQLite backup and the local pricing cache
are copied into a temporary directory. No usage records are printed. Results
measure HTTP responses, excluding browser paint, and do not flush OS caches.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic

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


def extract_baseline(ref: str, dest: Path) -> None:
    archive = subprocess.run(['git', 'archive', '--format=tar', ref], cwd=ROOT, check=True,
                             stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        # The archive is produced by Git from this repository. Avoid extracting links.
        members = [item for item in tar if item.isfile() or item.isdir()]
        tar.extractall(dest, members=members, filter='data')


def read_http(connection: HTTPConnection, path: str) -> dict | bytes:
    connection.request('GET', path, headers={'Connection': 'keep-alive'})
    with connection.getresponse() as response:
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f'{path.split("?")[0]} returned HTTP {response.status}')
        return json.loads(body) if path.startswith('/api/') else body


def launch(source: Path, cache: Path, db: Path, rates: Path, home: Path) -> dict:
    # Install markers are checked before invoking launch.sh. Point both versions
    # at the existing environment and prevent all dependency installation.
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'USER', 'LOGNAME') if key in os.environ}
    env.update({
        'HOME': str(home), 'T3CODE_HOME': str(home / 't3'), 'CODEX_HOME': str(home / 'codex'),
        'CLAUDE_CONFIG_DIR': str(home / 'claude'), 'GEMINI_HOME': str(home / 'gemini'),
        'AI_USAGE_DB_PATH': str(db), 'AI_USAGE_PRICING_CACHE': str(rates), 'XDG_CACHE_HOME': str(cache),
        'DASHBOARD_SOURCE_ROOT': str(ROOT), 'DASHBOARD_LOCAL_ONLY': 'true',
        'PYTHONPYCACHEPREFIX': str(home.parent / ('pycache-candidate' if source == ROOT else 'pycache-baseline')),
        'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1',
        'http_proxy': 'http://127.0.0.1:1', 'https_proxy': 'http://127.0.0.1:1', 'NO_PROXY': '127.0.0.1,localhost',
    })
    if os.environ.get('AI_USAGE_TIMEZONE'):
        env['AI_USAGE_TIMEZONE'] = os.environ['AI_USAGE_TIMEZONE']
    with closing(socket.socket()) as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    started = monotonic()
    process = subprocess.Popen([str(source / 'launch.sh'), '--no-browser', '--port', str(port)],
                               cwd=source, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    connection = HTTPConnection('127.0.0.1', port, timeout=90)
    try:
        while monotonic() - started < 30 and process.poll() is None:
            try:
                health = read_http(connection, '/api/health')
                if health.get('status') == 'ok':
                    break
            except (OSError, HTTPException):
                connection.close()
                try:
                    process.wait(timeout=0.005)
                except subprocess.TimeoutExpired:
                    pass
        else:
            raise RuntimeError('Server did not become healthy within 30 seconds')
        ready = monotonic() - started
        read_http(connection, '/')
        bill = read_http(connection, BILL)
        bill_time = monotonic() - started
        if not bill.get('store', {}).get('readable'):
            raise RuntimeError('Dashboard cannot read the copied store')
        details = read_http(connection, DETAILS)
        details_time = monotonic() - started
        landing = landing_from_summary(details)
        if bill.get('summary') != details.get('summary'):
            raise RuntimeError('Bill and details summaries differ')
        if 'landing' in bill and bill['landing'] != landing:
            raise RuntimeError('Bill landing fields differ from the full summary')
        return {'ready': ready, 'bill': bill_time, 'landing': bill_time if 'landing' in bill else details_time,
                'details': details_time, 'summary': bill['summary'], 'landing_data': landing,
                'details_data': comparable_details(details)}
    finally:
        connection.close()
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', default='origin/main', help='Git revision to compare')
    parser.add_argument('--pairs', type=int, default=7, help='Number of paired launches per state')
    parser.add_argument('--cold-only', action='store_true', help='Measure only empty dashboard caches')
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error('--pairs must be positive')
    marker = ROOT / '.venv/.ai-usage-dashboard-requirements'
    if not (ROOT / '.venv/bin/python').is_file() or not marker.is_file() or marker.read_bytes() != (ROOT / 'requirements.txt').read_bytes():
        parser.error('The project .venv and matching requirements marker are required. No packages were installed.')
    sys.path.insert(0, str(ROOT))
    from src.pricing import pricing_cache_path
    from src.usage_store import resolve_db_path
    from src.timezones import local_timezone

    with tempfile.TemporaryDirectory(prefix='dashboard-benchmark-') as directory:
        tmp = Path(directory)
        os.chmod(tmp, 0o700)
        base = tmp / 'baseline'
        base.mkdir()
        extract_baseline(args.baseline, base)
        if (base / 'requirements.txt').read_bytes() != marker.read_bytes():
            parser.error('Baseline requirements differ from the installed environment')
        db, changed, rates, home = tmp / 'usage.db', tmp / 'changed.db', tmp / 'rates.json', tmp / 'home'
        home.mkdir()
        backup(resolve_db_path(), db)
        backup(db, changed)
        if pricing_cache_path().is_file():
            shutil.copyfile(pricing_cache_path(), rates)
        # Separate bytecode caches are warmed equally before any measured launch.
        warmed = {name: launch(base if name == 'baseline' else ROOT, tmp / f'warmup-{name}',
                               db, rates, home) for name in ('baseline', 'candidate')}
        check_pair(warmed['baseline'], warmed['candidate'])
        records = {'cold': []} if args.cold_only else {'cold': [], 'restart': [], 'corrected': []}
        if not args.cold_only:
            now = datetime.now(local_timezone())
            cutoff = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            with closing(sqlite3.connect(changed)) as connection:
                row = select_correction(connection, cutoff.astimezone(timezone.utc), now.astimezone(timezone.utc))
            if row is None:
                parser.error('A current-month event is required for the correction scenario')
            primed = {name: launch(base if name == 'baseline' else ROOT, tmp / f'corrected-{name}',
                                   changed, rates, home) for name in ('baseline', 'candidate')}
            check_pair(primed['baseline'], primed['candidate'])
        for index in range(args.pairs):
            order = ('baseline', 'candidate') if index % 2 == 0 else ('candidate', 'baseline')
            for state in records:
                if state == 'corrected':
                    with closing(sqlite3.connect(changed)) as connection, connection:
                        apply_correction(connection, row)
                results = {}
                for name in order:
                    source = base if name == 'baseline' else ROOT
                    cache = tmp / f'{index}-{name}'
                    selected_db = changed if state == 'corrected' else db
                    if state == 'corrected':
                        cache = tmp / f'corrected-{name}'
                    results[name] = launch(source, cache, selected_db, rates, home)
                check_pair(results['baseline'], results['candidate'])
                records[state].append(results)
            print(f'Pair {index + 1}/{args.pairs} matched', flush=True)
        for state, pairs in records.items():
            for metric in ('ready', 'bill', 'landing', 'details'):
                before = statistics.median(pair['baseline'][metric] for pair in pairs)
                after = statistics.median(pair['candidate'][metric] for pair in pairs)
                print(f'{state:10} {metric:8} {before * 1000:8.1f} ms -> {after * 1000:8.1f} ms  {before / after:.2f}x')


if __name__ == '__main__':
    main()
