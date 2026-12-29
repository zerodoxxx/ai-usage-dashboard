"""Read-only SQLite access for backup, migration and retention utilities."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

DEFAULT_DB_RELATIVE_PATH = Path('.local/share/ai-usage/usage.db')
LEGACY_DB_RELATIVE_PATH = Path('.gemini/antigravity-cli/token_usage.db')


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    value = os.environ.get('AI_USAGE_DB_PATH')
    return Path(value).expanduser() if value else Path.home() / DEFAULT_DB_RELATIVE_PATH


def read_usage_sessions(provider: str, db_path: str | Path | None = None) -> list[SimpleNamespace]:
    """Read captured counters and manifests through one SQLite snapshot.

    Missing or malformed data fails closed for transcript retention. The
    utility never creates, initializes or migrates a usage database.
    """
    if provider != 'codex':
        raise ValueError('retention only supports Codex sessions')
    path = resolve_db_path(db_path).resolve()
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only = ON')
        conn.execute('BEGIN')
        # Retain the original reader's schema checks, including the columns
        # used to identify models and order sessions and events.
        required = {'session_id', 'provider', 'model', 'timestamp', 'input_tokens', 'cached_input_tokens',
                    'output_tokens', 'reasoning_output_tokens', 'total_tokens',
                    'cache_write_tokens', 'cache_write_5m_tokens', 'cache_write_1h_tokens',
                    'cache_write_mode', 'metadata_json', 'activity_at', 'end_time'}
        columns = {row[1] for row in conn.execute('PRAGMA table_info(sessions)')}
        event_columns = {row[1] for row in conn.execute('PRAGMA table_info(token_events)')}
        if not required <= columns or not {'session_id', 'provider', 'step_index'} <= event_columns:
            raise sqlite3.DatabaseError('usage database lacks required retention fields')
        rows = conn.execute("""
            SELECT s.*, EXISTS (SELECT 1 FROM token_events e
                WHERE e.provider = s.provider AND e.session_id = s.session_id) AS has_events
            FROM sessions s WHERE s.provider = ? ORDER BY s.session_id
        """, (provider,)).fetchall()
        result = []
        for row in rows:
            try:
                values = {name: row[name] for name in (
                    'input_tokens', 'cached_input_tokens', 'output_tokens',
                    'reasoning_output_tokens', 'total_tokens', 'cache_write_tokens',
                    'cache_write_5m_tokens', 'cache_write_1h_tokens')}
                if any(type(v) is not int or v < 0 for v in values.values()) or values['cached_input_tokens'] > values['input_tokens']:
                    continue
                if row['cache_write_mode'] == 'embedded_in_input':
                    for name in ('cache_write_tokens', 'cache_write_5m_tokens', 'cache_write_1h_tokens'):
                        values[name] = 0
                elif row['cache_write_mode'] != 'additive':
                    continue
                values['uncached_input_tokens'] = values['input_tokens'] - values['cached_input_tokens']
                metadata = json.loads(row['metadata_json'])
                if not isinstance(metadata, dict):
                    continue
                stored_id = str(row['session_id'])
                prefix = provider + ':'
                result.append(SimpleNamespace(id=stored_id.removeprefix(prefix), provider=provider,
                    tool=provider, usage=SimpleNamespace(**values), metadata=metadata,
                    events=[True] if row['has_events'] else [], activity_at=row['activity_at'],
                    end_time=row['end_time']))
            except (ValueError, TypeError, OverflowError, json.JSONDecodeError):
                continue
        return result
    finally:
        conn.close()
