#!/usr/bin/env python3
"""Measure native HTTP behavior using a private SQLite copy.

The source database is opened read-only and backed up with SQLite's backup API.
When a legacy baseline is provided, both servers use the same backup, local pricing data, timezone, and isolated
homes. No captured usage, model names, session IDs, response values, or server
logs are printed. Network proxies point at a closed loopback port. The servers
must not fetch external data. Operating system caches are not cleared and the
measurements exclude browser rendering.

All response fields are compared. Floating-point differences up to 1e-9 or
1e-12 relative are tolerated. Projections use an additional bounded tolerance
derived from elapsed wall time between responses and the existing one-minute
response-cache lifetime, plus two microdollars for rounding, because their run
rates depend on the time at which each cached response was built. The only
excluded fields are time bounds, pricing refresh timestamps, and store paths
listed in VOLATILE_PATHS. A skipped field is counted and reported; a missing
field, including a volatile one, is a mismatch.

Supply --baseline-dir to compare against an existing pre-rewrite Python checkout.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import os
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.benchmark_startup import apply_correction, backup, select_correction
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_db_path() -> Path:
    configured = os.environ.get('AI_USAGE_DB_PATH')
    return Path(configured).expanduser() if configured else Path.home() / '.local/share/ai-usage/usage.db'


def pricing_cache_path() -> Path:
    configured = os.environ.get('AI_USAGE_PRICING_CACHE')
    if configured:
        return Path(configured).expanduser()
    root = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache').expanduser()
    return root / 'ai-usage-dashboard/litellm-pricing.json'


def local_timezone():
    name = next((os.environ.get(k, '').strip().lstrip(':') for k in ('AI_USAGE_TIMEZONE', 'TZ')
                 if os.environ.get(k, '').strip()), '')
    if not name:
        with contextlib.suppress(OSError):
            local = str(Path('/etc/localtime').resolve())
            name = local.split('zoneinfo/', 1)[1] if 'zoneinfo/' in local else ''
    if not name:
        with contextlib.suppress(OSError):
            name = Path('/etc/timezone').read_text().strip()
    try:
        return ZoneInfo(name or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc

_LIBPROC = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True) if sys.platform == 'darwin' else None

VOLATILE_PATHS = {
    ('analytics', 'window_start'),
    ('analytics', 'window_end'),
    ('pricing', '__meta__', 'last_checked_at'),
    ('pricing', '__meta__', 'next_retry_at'),
    ('store', 'path'),
}
PROJECTION_PATHS = {('analytics', 'monthly_projection_usd'), ('analytics', 'projected_30d_usd')}
# Use protocol field names only; arbitrary object keys may contain private data.
FIELD_NAMES = frozenset('''view tool time_range timezone store summary analytics
landing models model_index timeline timeline_by_model timeline_by_tool hourly_timeline
weekday_hour heatmap_daily heatmap_by_model heatmap_by_tool sessions total offset limit
deferred pricing __meta__ last_checked_at next_retry_at path comparison benchmark
source_models destination_models cost_split_usd estimated unpriced priced
estimated_tokens unknown_tokens total_tokens input_tokens cached_input_tokens
output_tokens reasoning_output_tokens uncached_input cached_input total_input output
cache_write cost_cached_usd cost_uncached_usd savings_usd total_cost_usd call_count
session_count id title model provider key tools count source_model destination_model
monthly_projection_usd projected_30d_usd projection_days projection_basis window_start
window_end active_days daily_calls avg_tokens_per_session avg_cost_per_session_usd
top_sessions peak_day total_tokens cost_available cost_partial children breakdown
estimated_tokens estimated_call_count status available_efforts default_effort
error readable database_exists providers capture missing partial category rate
'''.split())

CASES = (
    ('bill', '/api/usage?tool=all&time_range=month&view=bill&include_window_bounds=false'),
    ('details', '/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false'
     '&include_cost_breakdown=true&defer=comparison,session_groups'),
    ('insights', '/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false'
     '&include_cost_breakdown=true'),
    ('all-time', '/api/usage?tool=all&time_range=all&view=summary&include_window_bounds=false'),
    ('codex', '/api/usage?tool=codex&time_range=7d&view=summary&include_window_bounds=false'),
    ('sessions', '/api/usage/sessions?tool=all&time_range=month&offset=0&limit=25'),
    ('groups', '/api/usage/sessions?tool=all&time_range=month&grouped=true&include_children=true'
     '&offset=0&limit=25'),
    ('search', '/api/usage/sessions?tool=all&time_range=all&q=codex&offset=0&limit=25'),
    ('routing', '/api/routing-simulation?tool=all&time_range=month&capability=true'),
    ('pricing', '/api/pricing'),
)


def public_key(key: str) -> str:
    return key if key in FIELD_NAMES else '<key>'


@dataclass
class Comparison:
    mismatches: list[str] = field(default_factory=list)
    skipped: dict[tuple[str, ...], int] = field(default_factory=dict)
    count: int = 0
    projection_rel_tol: float = 1e-12
    projection_count: int = 0
    fixed_clock: bool = False

    def fail(self, path: str, reason: str) -> None:
        self.count += 1
        if len(self.mismatches) < 3000:
            self.mismatches.append(f'{path}: {reason}')

    def compare(self, expected: Any, actual: Any, path: tuple[str, ...] = (),
                label: str = '$') -> None:
        if path in VOLATILE_PATHS:
            self.skipped[path] = self.skipped.get(path, 0) + 1
            return
        if path in PROJECTION_PATHS and isinstance(expected, (int, float)) and not isinstance(expected, bool):
            if isinstance(actual, (int, float)) and not isinstance(actual, bool):
                self.projection_count += 1
                if not math.isfinite(expected) or not math.isfinite(actual) or not math.isclose(
                    expected, actual, rel_tol=self.projection_rel_tol,
                    abs_tol=1e-9 if self.fixed_clock else 2e-6
                ):
                    self.fail(label, 'projection differs beyond clock tolerance')
                return
        if type(expected) is not type(actual):
            if (isinstance(expected, (int, float)) and not isinstance(expected, bool)
                    and isinstance(actual, (int, float)) and not isinstance(actual, bool)):
                if math.isclose(expected, actual,
                                rel_tol=0.0 if path and path[-1].endswith('_usd') else 1e-12,
                                abs_tol=1e-9):
                    return
            self.fail(label, 'type differs')
        elif isinstance(expected, dict):
            for key in sorted(expected.keys() | actual.keys()):
                next_label = f'{label}.{public_key(key)}'
                if key not in expected or key not in actual:
                    self.fail(next_label, 'field missing on one side')
                else:
                    self.compare(expected[key], actual[key], path + (key,), next_label)
        elif isinstance(expected, list):
            if len(expected) != len(actual):
                self.fail(label, 'length differs')
            for index, (left, right) in enumerate(zip(expected, actual)):
                self.compare(left, right, path + ('[]',), f'{label}[{index}]')
        elif isinstance(expected, float):
            if not math.isfinite(expected) or not math.isfinite(actual):
                self.fail(label, 'non-finite number')
            elif not math.isclose(expected, actual,
                                  rel_tol=0.0 if path and path[-1].endswith('_usd') else 1e-12,
                                  abs_tol=1e-9):
                self.fail(label, 'number differs')
        elif expected != actual:
            self.fail(label, 'value differs')


def footprint(pid: int) -> tuple[int, int] | None:
    """Return current and lifetime peak macOS physical footprint in bytes."""
    if _LIBPROC is None:
        return None
    values = (ctypes.c_uint64 * 40)()
    if _LIBPROC.proc_pid_rusage(pid, 4, ctypes.byref(values)):
        return None
    # struct rusage_info_v4 starts with a 16-byte UUID.
    return values[2 + 7], values[2 + 28]


def direct_children(pid: int) -> list[int]:
    """List direct child processes on macOS without launching another process."""
    if _LIBPROC is None:
        return []
    size = 32
    while size <= 4096:
        pids = (ctypes.c_int * size)()
        count = _LIBPROC.proc_listchildpids(pid, ctypes.byref(pids), ctypes.sizeof(pids))
        if count < 0:
            return []
        if count < size:
            return [child for child in pids[:count] if child > 0]
        size *= 2
    return [child for child in pids if child > 0]


class MemoryMonitor:
    """Sample parent plus direct children; the process lifetime peak remains separate."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.sampled_peak = 0
        self.max_children = 0
        self.available = False
        self.worker: threading.Thread | None = None
        if sys.platform == 'darwin':
            self.worker = threading.Thread(target=self.watch, daemon=True)
            self.worker.start()

    def sample(self) -> tuple[int, int, int, int] | None:
        parent = footprint(self.pid)
        if parent is None:
            return None
        children = [reading for pid in direct_children(self.pid) if (reading := footprint(pid)) is not None]
        current = parent[0] + sum(reading[0] for reading in children)
        with self.lock:
            self.available = True
            self.sampled_peak = max(self.sampled_peak, current)
            self.max_children = max(self.max_children, len(children))
            return parent[0], sum(reading[0] for reading in children), parent[1], self.sampled_peak

    def watch(self) -> None:
        while not self.stop_event.is_set():
            self.sample()
            self.stop_event.wait(0.1)

    def close(self) -> None:
        self.stop_event.set()
        if self.worker is not None:
            self.worker.join(timeout=1)


# Python's application imports its own datetime classes. Freezing them here
# keeps the benchmark-only change inside this child process and also controls
# health timestamps, response-cache minutes, rolling windows and projections.
PYTHON_FIXED_CLOCK_BOOTSTRAP = """
import os
import runpy
import sys
from datetime import datetime as RealDateTime
from src.parsers import aggregator
import src.app as application

fixed = RealDateTime.fromisoformat(os.environ['AI_USAGE_BENCHMARK_NOW'])
class FixedDateTime(RealDateTime):
    @classmethod
    def now(cls, tz=None):
        return fixed.astimezone(tz) if tz is not None else fixed.astimezone().replace(tzinfo=None)

aggregator.datetime = FixedDateTime
application.datetime = FixedDateTime
sys.argv[0] = 'run.py'
runpy.run_path('run.py', run_name='__main__')
"""


@dataclass
class Reply:
    status: int
    data: Any
    etag: str | None
    elapsed_ms: float
    received_at: float


class Server:
    def __init__(self, name: str, executable: Path, db: Path, home: Path,
                 rates: Path, python: bool, timeout: float,
                 fixed_clock: datetime | None = None, source: Path = ROOT) -> None:
        self.name = name
        self.timeout = timeout
        home.mkdir(mode=0o700, parents=True)
        self.env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR',
                    'USER', 'LOGNAME', 'AI_USAGE_TIMEZONE', 'TZ') if key in os.environ}
        self.env.update({
            'HOME': str(home), 'XDG_CACHE_HOME': str(home / 'cache'),
            'T3CODE_HOME': str(home / 't3'), 'CODEX_HOME': str(home / 'codex'),
            'CLAUDE_CONFIG_DIR': str(home / 'claude'), 'GEMINI_HOME': str(home / 'gemini'),
            'AI_USAGE_DB_PATH': str(db), 'AI_USAGE_PRICING_CACHE': str(rates),
            'AI_USAGE_OFFLINE': '1', 'AI_USAGE_T3_SYNC': '0', 'AI_USAGE_PREWARM': '0',
            'DASHBOARD_LOCAL_ONLY': 'true', 'PYTHONDONTWRITEBYTECODE': '1',
            'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1',
            'http_proxy': 'http://127.0.0.1:1', 'https_proxy': 'http://127.0.0.1:1',
            'NO_PROXY': '127.0.0.1,localhost',
        })
        if fixed_clock is not None:
            self.env['AI_USAGE_BENCHMARK_NOW'] = fixed_clock.isoformat()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            self.port = listener.getsockname()[1]
        if python:
            command = ([str(executable), '-c', PYTHON_FIXED_CLOCK_BOOTSTRAP]
                       if fixed_clock is not None else [str(executable), 'run.py'])
            command += ['--port', str(self.port), '--no-reload']
        else:
            command = [str(executable), '--port', str(self.port), '--no-browser']
        self.started = time.monotonic()
        self.proc = subprocess.Popen(command, cwd=source, env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.monitor = MemoryMonitor(self.proc.pid)
        try:
            while time.monotonic() - self.started < 30 and self.proc.poll() is None:
                try:
                    health = self.request('/api/health')
                    if health.status == 200:
                        break
                except (OSError, HTTPException):
                    try:
                        self.proc.wait(timeout=0.01)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                raise RuntimeError(f'{name} server did not become healthy within 30 seconds')
            if fixed_clock is not None:
                try:
                    observed = datetime.fromisoformat(health.data['timestamp'])
                    if observed.tzinfo is None or observed != fixed_clock:
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    raise RuntimeError(
                        f'{name} did not use the fixed clock' + (
                            '; rebuild Rust with the benchmark-clock feature' if not python else ''
                        )
                    ) from None
        except BaseException:
            self.close()
            raise
        self.ready_ms = (time.monotonic() - self.started) * 1000

    def request(self, path: str, etag: str | None = None) -> Reply:
        headers = {'Connection': 'close'}
        if etag:
            headers['If-None-Match'] = etag
        started = time.monotonic()
        with contextlib.closing(HTTPConnection('127.0.0.1', self.port, timeout=self.timeout)) as conn:
            conn.request('GET', path, headers=headers)
            with conn.getresponse() as response:
                payload = response.read()
                received_at = time.monotonic()
                elapsed = (received_at - started) * 1000
                try:
                    data = json.loads(payload) if payload else None
                except (UnicodeError, json.JSONDecodeError):
                    # Never print a server body that could contain user data.
                    raise RuntimeError(f'{self.name} returned invalid JSON') from None
                return Reply(response.status, data, response.getheader('ETag'), elapsed, received_at)

    def close(self) -> None:
        self.monitor.close()
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def check_reply(comparison: Comparison, case: str, left: Reply, right: Reply) -> None:
    if left.status != right.status:
        comparison.fail(case, f'HTTP status differs ({left.status}, {right.status})')
    elif left.status != 200:
        comparison.fail(case, f'both servers returned HTTP {left.status}')
    else:
        # A cached body can contain projections calculated up to one minute
        # earlier. The projection uses at least one elapsed day, giving this
        # conservative bound even when the two bodies were built separately.
        comparison.projection_rel_tol = (1e-12 if comparison.fixed_clock else
                                         (abs(left.received_at - right.received_at) + 60) / 86400 + 1e-12)
        comparison.compare(left.data, right.data, label=case)


def revalidate(comparison: Comparison, server: Server, path: str, reply: Reply, case: str) -> None:
    if not reply.etag:
        comparison.fail(case, f'{server.name} response has no ETag')
        return
    repeated = server.request(path, reply.etag)
    if repeated.status != 304 or repeated.data is not None:
        comparison.fail(case, f'{server.name} conditional request did not return an empty 304')


def run_pair(reference: Server | None, candidate: Server, comparison: Comparison, state: str,
             samples: dict[tuple[str, str, str], list[float]], reverse: bool,
             custom: str) -> dict[str, Reply]:
    print(f'  Checking {state} responses', flush=True)
    bill: dict[str, Reply] = {}
    cases = (*CASES, ('custom', custom))
    servers = [candidate] if reference is None else ([candidate, reference] if reverse else [reference, candidate])
    for case, path in cases:
        results = {}
        for server in servers:
            reply = results[server.name] = server.request(path)
            samples.setdefault((state, case, server.name), []).append(reply.elapsed_ms)
            if reply.status != 200:
                comparison.fail(f'{state}.{case}', f'{server.name} returned HTTP {reply.status}')
        if reference is not None:
            check_reply(comparison, f'{state}.{case}', results[reference.name], results[candidate.name])
        if case == 'bill':
            bill = results
        if case in ('bill', 'details'):
            for server in servers:
                if results[server.name].status == 200:
                    revalidate(comparison, server, path, results[server.name], f'{state}.{case}.etag')
        source_reply = results[reference.name] if reference else results[candidate.name]
        if case == 'routing' and source_reply.status == 200 and isinstance(source_reply.data, dict):
            sources = source_reply.data.get('source_models', [])
            destinations = source_reply.data.get('destination_models', [])
            if sources and destinations:
                source, destination = sources[0], destinations[0]
                args = {'tool': 'all', 'time_range': 'month', 'capability': 'true',
                        'source_model': source['canonical_model'],
                        'destination_model': destination['canonical_model']}
                if source.get('provider'):
                    args['source_provider'] = source['provider']
                if destination.get('provider'):
                    args['destination_provider'] = destination['provider']
                scenario = '/api/routing-simulation?' + urlencode(args)
                answer = {}
                for server in servers:
                    reply = answer[server.name] = server.request(scenario)
                    samples.setdefault((state, 'scenario', server.name), []).append(reply.elapsed_ms)
                    if reply.status != 200:
                        comparison.fail(f'{state}.scenario', f'{server.name} returned HTTP {reply.status}')
                if reference is not None:
                    check_reply(comparison, f'{state}.scenario', answer[reference.name], answer[candidate.name])
            else:
                print(f'  {state}.scenario skipped: no source or destination models', flush=True)
    return bill


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT / 'target/release/ai-usage-dashboard')
    parser.add_argument('--db', type=Path, help='source SQLite database, opened read-only')
    parser.add_argument('--pairs', type=int, default=1, help='fresh server pairs, default 1')
    parser.add_argument('--timeout', type=float, default=120.0, help='per-request timeout in seconds')
    parser.add_argument('--baseline-dir', type=Path, help='explicit pre-rewrite Python source directory')
    parser.add_argument('--rates', type=Path, help='pricing cache to copy (default: locally configured cache)')
    parser.add_argument('--fixed-clock', nargs='?', const='now', metavar='ISO8601',
                        help='pin server clocks to now, or an explicit timezone-aware ISO8601 instant; '
                             'requires a Rust build with the benchmark-clock feature')
    args = parser.parse_args()
    if args.pairs < 1 or args.timeout <= 0:
        parser.error('--pairs and --timeout must be positive')
    candidate = args.binary.resolve()
    if not candidate.is_file():
        parser.error('native executable is missing')
    baseline = args.baseline_dir.resolve() if args.baseline_dir else None
    if baseline and (not (baseline / 'run.py').is_file() or not (baseline / 'src/app.py').is_file()):
        parser.error('baseline directory must contain run.py and src/app.py')
    if args.rates and not args.rates.is_file():
        parser.error('pricing cache is missing')
    fixed_clock = None
    if args.fixed_clock:
        try:
            fixed_clock = (datetime.now(local_timezone()) if args.fixed_clock == 'now'
                           else datetime.fromisoformat(args.fixed_clock))
            if fixed_clock.tzinfo is None:
                raise ValueError
            fixed_clock = fixed_clock.astimezone(local_timezone())
        except ValueError:
            parser.error('--fixed-clock requires a timezone-aware ISO8601 instant')
        print(f'Benchmark clock pinned: {fixed_clock.isoformat()}', flush=True)
    comparison = Comparison(fixed_clock=fixed_clock is not None)
    samples: dict[tuple[str, str, str], list[float]] = {}
    memories: dict[str, list[tuple[int, int, int, int, int]]] = {'python': [], 'candidate': []}
    with tempfile.TemporaryDirectory(prefix='dashboard-native-check-') as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        db = root / 'usage.db'
        backup(args.db or resolve_db_path(), db)
        rates = root / 'rates.json'
        rate_source = args.rates or pricing_cache_path()
        if rate_source.is_file():
            shutil.copyfile(rate_source, rates)
        now = fixed_clock or datetime.now(local_timezone())
        cutoff = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        custom = '/api/usage?' + urlencode({
            'tool': 'all', 'time_range': 'custom',
            'start': (now.date() - timedelta(days=7)).isoformat(),
            'end': (now.date() - timedelta(days=1)).isoformat(),
            'view': 'summary', 'include_window_bounds': 'false',
        })
        with contextlib.closing(sqlite3.connect(db)) as connection:
            event_id = select_correction(connection, cutoff.astimezone(timezone.utc), now.astimezone(timezone.utc))
        if event_id is None:
            raise RuntimeError('The database needs an ordinary current-month event for the correction check')
        for index in range(args.pairs):
            with contextlib.ExitStack() as stack:
                original = None
                if baseline is not None:
                    original = Server('python', Path(sys.executable), db, root / f'python-{index}', rates,
                                      True, args.timeout, fixed_clock, baseline)
                    stack.callback(original.close)
                proposed = Server('candidate', candidate, db, root / f'candidate-{index}', rates,
                                  False, args.timeout, fixed_clock)
                stack.callback(proposed.close)
                servers = ([original] if original else []) + [proposed]
                for server in servers:
                    samples.setdefault(('startup', 'health', server.name), []).append(server.ready_ms)
                run_pair(original, proposed, comparison, 'cold', samples, index % 2 == 1, custom)
                before = run_pair(original, proposed, comparison, 'warm', samples, index % 2 == 0, custom)
                with contextlib.closing(sqlite3.connect(db)) as connection, connection:
                    apply_correction(connection, event_id)
                after = run_pair(original, proposed, comparison, 'corrected', samples, index % 2 == 1, custom)
                for server in servers:
                    if before[server.name].status == after[server.name].status == 200:
                        try:
                            old = before[server.name].data['summary']['total_tokens']
                            new = after[server.name].data['summary']['total_tokens']
                        except (KeyError, TypeError):
                            comparison.fail(f'corrected.bill.{server.name}', 'summary token count missing')
                            continue
                        if not isinstance(old, int) or not isinstance(new, int) or new != old + 1:
                            comparison.fail(f'corrected.bill.{server.name}', 'corrected token was not observed')
                for server in servers:
                    memory = server.monitor.sample()
                    if memory is not None:
                        memories[server.name].append((*memory, server.monitor.max_children))
            print(f'Pair {index + 1}/{args.pairs} completed; cumulative mismatches: {comparison.count}', flush=True)
    if baseline:
        print('Volatile fields excluded, with counts:')
        for path in sorted(VOLATILE_PATHS):
            print(f"  {'.'.join(path)}: {comparison.skipped.get(path, 0)}")
        projection_label = 'Clock-pinned' if comparison.fixed_clock else 'Clock-tolerant'
        print(f'{projection_label} projected amounts checked: {comparison.projection_count}')
    for message in sorted(comparison.mismatches, key=lambda value: ('.pricing.' in value or '.pricing:' in value, value))[:100]:
        print(f'MISMATCH {message}')
    if comparison.count > min(100, len(comparison.mismatches)):
        print(f'Additional mismatches omitted: {comparison.count - min(100, len(comparison.mismatches))}')
    print('Median HTTP times in milliseconds' + (' (Python / candidate):' if baseline else ' (candidate):'))
    for state, case in dict.fromkeys((state, case) for state, case, _ in samples):
        right = statistics.median(samples[state, case, 'candidate'])
        if baseline:
            left = statistics.median(samples[state, case, 'python'])
            print(f'  {state:10} {case:10} {left:9.2f} / {right:9.2f}')
        else:
            print(f'  {state:10} {case:10} {right:9.2f}')
    for name, values in memories.items():
        if values:
            print(f'{name} after workload: parent footprint '
                  f'{statistics.median(v[0] for v in values) / 1048576:.1f} MiB, '
                  f'direct children footprint {statistics.median(v[1] for v in values) / 1048576:.1f} MiB, '
                  f'parent lifetime peak {statistics.median(v[2] for v in values) / 1048576:.1f} MiB, '
                  f'parent + direct children sampled peak {statistics.median(v[3] for v in values) / 1048576:.1f} MiB '
                  f'(100 ms sampling; up to {max(v[4] for v in values)} concurrent direct children observed)')
    print('Scope: copied usage data; no provider lineage or T3 profiles; browser and OS cache flush excluded.')
    return 1 if comparison.count else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        # Our RuntimeError messages contain only operation names and status codes.
        print(f'Benchmark failed: {error}', file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, sqlite3.Error, HTTPException) as error:
        print(f'Benchmark failed: {type(error).__name__}', file=sys.stderr)
        raise SystemExit(2) from None
