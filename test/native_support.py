"""Private native-dashboard fixtures for desktop JavaScript integration checks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
from urllib.parse import urlencode
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


class NativeDashboard:
    def __init__(self, root: Path):
        self.root = root
        self.db = root / 'usage.db'
        self.home = root / 'home'
        self.home.mkdir()
        with sqlite3.connect(self.db) as connection:
            connection.executescript((ROOT / 'native/writer/schema.sql').read_text())
            connection.execute('PRAGMA user_version=1')
        self.process = None

    def add(self, tool: str, model: str, day: str, tokens: int, *, output: int = 0,
            reported: float | None = None) -> None:
        timestamp = f'{day}T12:00:00+00:00'
        with sqlite3.connect(self.db) as connection:
            serial = connection.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
            session = f'{tool}:synthetic-{serial}' if tool != 'antigravity' else f'synthetic-{serial}'
            extra = (reported, 'reported' if reported is not None else 'unpriced')
            connection.execute('''INSERT INTO sessions
                (session_id, timestamp, date, model, title, provider, cache_write_mode,
                 input_tokens, output_tokens, total_tokens, call_count, updated_at,
                 created_at, activity_at, reported_cost_usd, cost_source, metadata_json)
                 VALUES(?,?,?,?,?,?,'additive',?,?,?,1,?,?,?,?,?,?)''',
                (session, timestamp, day, model, f'Test {serial}', tool, tokens, output,
                 tokens + output, timestamp, timestamp, timestamp, *extra,
                 json.dumps({'token_source': 'reported'})))
            connection.execute('''INSERT INTO token_events
                (session_id, step_index, timestamp, model, provider, cache_write_mode,
                 input_tokens, output_tokens, total_tokens, event_id, reported_cost_usd, cost_source)
                 VALUES(?,0,?,?,?,'additive',?,?,?,?,?,?)''',
                (session, timestamp, model, tool, tokens, output, tokens + output,
                 f'event-{serial}', *extra))

    def start(self):
        binary = Path(os.environ.get('AI_USAGE_TEST_BINARY', ROOT / 'target/release/ai-usage-dashboard'))
        env = {**os.environ, 'HOME': str(self.home), 'AI_USAGE_DB_PATH': str(self.db),
               'XDG_CACHE_HOME': str(self.root / 'cache'), 'AI_USAGE_TIMEZONE': 'UTC',
               'AI_USAGE_PRICING_CACHE': str(self.root / 'pricing.json'),
               'T3CODE_HOME': str(self.root / 't3'), 'CODEX_HOME': str(self.root / 'codex'),
               'CLAUDE_CONFIG_DIR': str(self.root / 'claude'), 'GEMINI_HOME': str(self.root / 'gemini'),
               'AI_USAGE_OFFLINE': '1', 'AI_USAGE_T3_SYNC': '0', 'AI_USAGE_PREWARM': '0'}
        self.process = subprocess.Popen([str(binary), '--port', '0', '--no-browser'],
                                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True)
        ready, _, _ = select.select([self.process.stdout], [], [], 15)
        if not ready:
            self.close()
            raise RuntimeError('Native test server did not announce its address')
        self.address = self.process.stdout.readline().strip()
        assert self.address.startswith('http://127.0.0.1:')
        return self

    def get(self, path: str, **query):
        url = self.address + path
        if query:
            url += '?' + urlencode(query)
        with urlopen(url, timeout=15) as response:
            body = response.read()
            return json.loads(body) if path.startswith('/api/') else body.decode()

    def close(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
            self.process.stdout.close()
            self.process.stderr.close()
            self.process = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()
