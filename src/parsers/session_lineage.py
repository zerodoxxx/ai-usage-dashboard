"""Read explicit parent links without reading any provider transcripts."""
from __future__ import annotations

import os
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Iterable

from src.agy_usage import ANTIGRAVITY_DATA_DIR_NAMES

SessionKey = tuple[str, str]
ParentEdge = tuple[SessionKey, SessionKey]

_T3_PROVIDERS = {"antigravity": "antigravity", "claudeAgent": "claude-code", "codex": "codex"}
_PARENTS_CACHE_TTL = 30
_PARENTS_CACHE: tuple[float, dict[SessionKey, SessionKey]] | None = None
_T3_EDGES_SQL = """
    SELECT child.provider,
           CASE WHEN json_valid(child.payload_json)
                THEN json_extract(child.payload_json, '$.nativeThreadRef.nativeId') END,
           parent.provider,
           CASE WHEN json_valid(parent.payload_json)
                THEN json_extract(parent.payload_json, '$.nativeThreadRef.nativeId') END
      FROM orchestration_v2_projection_subagents AS agent
      JOIN orchestration_v2_projection_nodes AS node ON node.node_id = agent.parent_node_id
      JOIN orchestration_v2_projection_provider_threads AS parent
        ON parent.provider_thread_id = node.provider_thread_id
      JOIN orchestration_v2_projection_provider_threads AS child
        ON child.provider_thread_id = agent.provider_thread_id
     WHERE agent.origin = 'app_owned'
"""
_T3_FALLBACK_EDGES_SQL = """
    SELECT child.provider,
           CASE WHEN json_valid(child.payload_json)
                THEN json_extract(child.payload_json, '$.nativeThreadRef.nativeId') END,
           parent.provider,
           CASE WHEN json_valid(parent.payload_json)
                THEN json_extract(parent.payload_json, '$.nativeThreadRef.nativeId') END
      FROM orchestration_v2_projection_subagents AS agent
      JOIN orchestration_v2_projection_nodes AS node ON node.node_id = agent.parent_node_id
      JOIN orchestration_v2_projection_provider_threads AS child
        ON child.provider_thread_id = agent.provider_thread_id
      JOIN orchestration_v2_projection_provider_threads AS parent
        ON parent.thread_id = node.thread_id AND parent.owner_node_id IS NULL
     WHERE agent.origin = 'app_owned'
       AND node.kind = 'root_turn'
       AND node.thread_id = agent.thread_id
       AND node.provider_thread_id IS NULL
       AND 1 = (SELECT count(*) FROM orchestration_v2_projection_provider_threads AS candidate
                 WHERE candidate.thread_id = node.thread_id AND candidate.owner_node_id IS NULL)
"""


def _home(default: str, *overrides: str) -> Path:
    return Path(next((value for key in overrides if (value := os.environ.get(key))), default)).expanduser()


def _rows(path: Path, sql: str) -> list[tuple]:
    try:
        if not path.is_file():
            return []
        # A normal read-only connection sees committed data from a live WAL.
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as connection:
            return connection.execute(sql).fetchall()
    except (OSError, sqlite3.Error):
        return []


def _key(provider: str, native_id: object) -> SessionKey | None:
    if isinstance(native_id, str) and native_id.strip():
        return provider, native_id
    return None


def _native_edges(projects: Path) -> Iterable[ParentEdge]:
    for path in projects.glob("*/*/subagents/agent-*.jsonl"):
        yield ("claude-code", path.stem), ("claude-code", path.parents[1].name)

    codex_db = _home("~/.codex", "CODEX_HOME") / "state_5.sqlite"
    for child_id, parent_id in _rows(
        codex_db, "SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges",
    ):
        child, parent = _key("codex", child_id), _key("codex", parent_id)
        if child and parent:
            yield child, parent

    gemini_home = _home("~/.gemini", "GEMINI_HOME")
    for directory in ANTIGRAVITY_DATA_DIR_NAMES:
        for child_id, parent_id in _rows(
            gemini_home / directory / "conversation_summaries.db",
            "SELECT conversation_id, parent_conversation_id FROM conversation_summaries "
            "WHERE parent_conversation_id IS NOT NULL AND parent_conversation_id <> ''",
        ):
            child, parent = _key("antigravity", child_id), _key("antigravity", parent_id)
            if child and parent:
                yield child, parent


def _t3_edges() -> Iterable[ParentEdge]:
    database = _home("~/.t3", "T3CODE_HOME") / "userdata" / "statev2.sqlite"
    rows = _rows(database, _T3_EDGES_SQL) + _rows(database, _T3_FALLBACK_EDGES_SQL)
    for child_driver, child_id, parent_driver, parent_id in rows:
        child_provider = _T3_PROVIDERS.get(child_driver)
        parent_provider = _T3_PROVIDERS.get(parent_driver)
        if child_provider and parent_provider:
            child, parent = _key(child_provider, child_id), _key(parent_provider, parent_id)
            if child and parent:
                yield child, parent


def _unambiguous(edges: Iterable[ParentEdge]) -> dict[SessionKey, SessionKey]:
    parents_by_child: dict[SessionKey, set[SessionKey]] = defaultdict(set)
    for child, parent in edges:
        if child != parent:
            parents_by_child[child].add(parent)
    return {
        child: next(iter(parents))
        for child, parents in parents_by_child.items()
        if len(parents) == 1
    }


def read_session_parents() -> dict[SessionKey, SessionKey]:
    """Return raw child-to-immediate-parent links keyed by canonical provider and ID."""
    global _PARENTS_CACHE
    now = time.monotonic()
    if _PARENTS_CACHE is not None and now - _PARENTS_CACHE[0] < _PARENTS_CACHE_TTL:
        return _PARENTS_CACHE[1]
    projects = _home("~/.claude", "CLAUDE_CONFIG_DIR", "CLAUDE_DIR") / "projects"
    explicit = _unambiguous(_t3_edges()) | _unambiguous(_native_edges(projects))
    _PARENTS_CACHE = (now, explicit)
    return explicit
