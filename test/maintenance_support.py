"""Synthetic SQLite and native-capture fixtures for maintenance tests."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / 'native/writer/schema.sql'


@dataclass
class TokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    preserve_total: bool = True


@dataclass
class UsageEvent:
    timestamp: datetime | str
    usage: TokenUsage
    model: str
    event_id: str = ''
    metadata: dict = field(default_factory=dict)


@dataclass
class UsageSession:
    id: str
    tool: str
    provider: str
    model: str
    start_time: datetime | str | None = None
    end_time: datetime | str | None = None
    activity_at: datetime | str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    events: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    call_count: int = 1


def ensure_schema(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA.read_text())
        db.execute('PRAGMA user_version=1')


def _time(value: datetime | str | None) -> str:
    return value.isoformat() if isinstance(value, datetime) else value or datetime.now(timezone.utc).isoformat()


def write_usage_sessions(provider: str, sessions: list[UsageSession], *, db_path: Path) -> int:
    if not db_path.exists():
        ensure_schema(db_path)
    with sqlite3.connect(db_path) as db:
        for session in sessions:
            sid = f'{provider}:{session.id}'
            stamp = _time(session.start_time)
            u = session.usage
            db.execute('''INSERT OR REPLACE INTO sessions(session_id,provider,timestamp,date,model,
              updated_at,activity_at,end_time,input_tokens,cached_input_tokens,output_tokens,
              reasoning_output_tokens,total_tokens,cache_write_tokens,cache_write_5m_tokens,cache_write_1h_tokens,
              cache_write_mode,metadata_json,call_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
              (sid,provider,stamp,stamp[:10],session.model,stamp,_time(session.activity_at),_time(session.end_time),
               u.input_tokens,u.cached_input_tokens,u.output_tokens,u.reasoning_output_tokens,u.total_tokens,
               u.cache_write_tokens,u.cache_write_5m_tokens,u.cache_write_1h_tokens,'additive',json.dumps(session.metadata),session.call_count))
            db.execute('DELETE FROM token_events WHERE provider=? AND session_id=?',(provider,sid))
            for i, e in enumerate(session.events):
                v=e.usage
                db.execute('''INSERT INTO token_events(session_id,provider,step_index,timestamp,model,event_id,
                  input_tokens,cached_input_tokens,output_tokens,reasoning_output_tokens,total_tokens,
                  cache_write_tokens,cache_write_5m_tokens,cache_write_1h_tokens,cache_write_mode,metadata_json)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (sid,provider,i,_time(e.timestamp),e.model,e.event_id,v.input_tokens,v.cached_input_tokens,
                   v.output_tokens,v.reasoning_output_tokens,v.total_tokens,v.cache_write_tokens,
                   v.cache_write_5m_tokens,v.cache_write_1h_tokens,'additive',json.dumps(e.metadata)))
    return len(sessions)


def mark_provider_capture_enabled(provider: str, *, db_path: Path) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute('INSERT OR REPLACE INTO usage_capture_state(provider,enabled,updated_at) VALUES (?,1,?)',
                   (provider,_time(None)))


def read_usage_sessions(provider: str, *, db_path: Path) -> list[UsageSession]:
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        sessions=[]
        for row in db.execute('SELECT * FROM sessions WHERE provider=? ORDER BY session_id',(provider,)):
            def tokens(item):
                return TokenUsage(**{name:item[name] for name in ('input_tokens','cached_input_tokens',
                    'output_tokens','reasoning_output_tokens','total_tokens','cache_write_tokens',
                    'cache_write_5m_tokens','cache_write_1h_tokens')})
            events=[UsageEvent(timestamp=e['timestamp'],usage=tokens(e),model=e['model'],event_id=e['event_id'] or '',metadata=json.loads(e['metadata_json']))
                    for e in db.execute('SELECT * FROM token_events WHERE provider=? AND session_id=? ORDER BY step_index',(provider,row['session_id']))]
            sessions.append(UsageSession(id=row['session_id'].removeprefix(provider+':'),tool=provider,provider=provider,
                model=row['model'],start_time=row['start_time'],end_time=row['end_time'],activity_at=row['activity_at'],
                usage=tokens(row),events=events,metadata=json.loads(row['metadata_json']),call_count=row['call_count']))
        return sessions


def capture_native(path: Path, thread_id: str, codex_dir: Path, db_path: Path) -> None:
    binary = Path(os.environ.get('AI_USAGE_TEST_BINARY', ROOT / 'target/release/ai-usage-dashboard'))
    env={**os.environ,'HOME':str(codex_dir.parent),'AI_USAGE_OFFLINE':'1', 'CODEX_HOME':str(codex_dir)}
    result=subprocess.run([str(binary),'codex-hook','--db',str(db_path),'--codex-dir',str(codex_dir)],
        input=json.dumps({'hook_event_name':'Stop','session_id':thread_id,'transcript_path':str(path)}),
        text=True,capture_output=True,env=env,timeout=15)
    assert result.returncode==0, result.stderr
    assert read_usage_sessions('codex',db_path=db_path)
