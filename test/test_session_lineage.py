"""Regression coverage for the local session lineage metadata sources."""
import sqlite3
from contextlib import closing

from src.parsers import session_lineage
from src.parsers.session_lineage import read_session_parents


def setup_function():
    session_lineage._PARENTS_CACHE = None


def _homes(tmp_path, monkeypatch):
    homes = {}
    for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_HOME", "T3CODE_HOME"):
        homes[variable] = tmp_path / variable
        monkeypatch.setenv(variable, str(homes[variable]))
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(tmp_path / "usage.db"))
    return homes


def _database(path, schema):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(schema)


def test_native_paths_and_spawn_edges(tmp_path, monkeypatch):
    homes = _homes(tmp_path, monkeypatch)
    subagents = homes["CLAUDE_CONFIG_DIR"] / "projects" / "project" / "driver" / "subagents"
    subagents.mkdir(parents=True)
    (subagents / "agent-child.jsonl").write_text("invalid JSON: only the path is needed")
    (subagents / "metadata.jsonl").touch()
    _database(homes["CODEX_HOME"] / "state_5.sqlite", """
        CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT, status TEXT);
        INSERT INTO thread_spawn_edges VALUES ('parent', 'worker', 'closed'),
            ('worker', 'nested', 'open'), ('self', 'self', 'open'), ('', 'empty', 'open'),
            ('one', 'ambiguous', 'closed'), ('two', 'ambiguous', 'open');
    """)
    _database(homes["GEMINI_HOME"] / "antigravity-cli" / "conversation_summaries.db", """
        CREATE TABLE conversation_summaries(conversation_id TEXT, parent_conversation_id TEXT);
        INSERT INTO conversation_summaries VALUES
            ('agy-worker', 'agy-parent'), ('agy-nested', 'agy-worker'), ('agy-root', NULL);
    """)
    assert read_session_parents() == {
        ("claude-code", "agent-child"): ("claude-code", "driver"),
        ("codex", "worker"): ("codex", "parent"),
        ("codex", "nested"): ("codex", "worker"),
        ("antigravity", "agy-worker"): ("antigravity", "agy-parent"),
        ("antigravity", "agy-nested"): ("antigravity", "agy-worker"),
    }


def test_t3_joins_native_ids_and_defers_to_native_edges(tmp_path, monkeypatch):
    homes = _homes(tmp_path, monkeypatch)
    _database(homes["CODEX_HOME"] / "state_5.sqlite", """
        CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT);
        INSERT INTO thread_spawn_edges VALUES ('native-parent', 'codex-child');
    """)
    _database(homes["T3CODE_HOME"] / "userdata" / "statev2.sqlite", """
        CREATE TABLE orchestration_v2_projection_subagents(
            parent_node_id TEXT, provider_thread_id TEXT, origin TEXT
        );
        CREATE TABLE orchestration_v2_projection_nodes(node_id TEXT, provider_thread_id TEXT);
        CREATE TABLE orchestration_v2_projection_provider_threads(
            provider_thread_id TEXT, provider TEXT, payload_json TEXT
        );
        INSERT INTO orchestration_v2_projection_subagents VALUES
            ('node1', 'p2', 'app_owned'),
            ('node1', 'p3', 'app_owned'),
            ('node1', 'p4', 'provider_native'),
            ('node1', 'p5', 'app_owned'),
            ('node2', 'p6', 'app_owned'),
            ('node2', 'p7', 'app_owned');
        INSERT INTO orchestration_v2_projection_nodes VALUES ('node1', 'p1'), ('node2', 'p2');
        INSERT INTO orchestration_v2_projection_provider_threads VALUES
            ('p1', 'claudeAgent', '{"nativeThreadRef":{"nativeId":"claude-parent"}}'),
            ('p2', 'antigravity', '{"nativeThreadRef":{"nativeId":"agy-child"}}'),
            ('p3', 'codex', '{"nativeThreadRef":{"nativeId":"codex-child"}}'),
            ('p4', 'codex', '{"nativeThreadRef":{"nativeId":"ignored-native"}}'),
            ('p5', 'codex', 'invalid JSON'),
            ('p6', 'claudeAgent', '{"nativeThreadRef":{"nativeId":"claude-nested"}}'),
            ('p7', 'claudeAgent', '{"nativeThreadRef":{"nativeId":"agent-present"}}');
    """)
    projects_dir = homes["CLAUDE_CONFIG_DIR"] / "projects"
    native = projects_dir / "project" / "native-driver" / "subagents"
    native.mkdir(parents=True)
    (native / "agent-present.jsonl").touch()
    assert read_session_parents() == {
        ("antigravity", "agy-child"): ("claude-code", "claude-parent"),
        ("codex", "codex-child"): ("codex", "native-parent"),
        ("claude-code", "claude-nested"): ("antigravity", "agy-child"),
        ("claude-code", "agent-present"): ("claude-code", "native-driver"),
    }


def test_session_parents_cache_reads_sources_once(monkeypatch):
    calls = {"t3": 0, "native": 0}

    def t3_edges():
        calls["t3"] += 1
        return [(('codex', 'child'), ('codex', 'parent'))]

    def native_edges(_projects):
        calls["native"] += 1
        return []

    monkeypatch.setattr(session_lineage, "_t3_edges", t3_edges)
    monkeypatch.setattr(session_lineage, "_native_edges", native_edges)
    first = read_session_parents()
    second = read_session_parents()

    assert first == second == {("codex", "child"): ("codex", "parent")}
    assert calls == {"t3": 1, "native": 1}


def test_missing_and_older_sources_are_optional(tmp_path, monkeypatch):
    homes = _homes(tmp_path, monkeypatch)
    _database(homes["GEMINI_HOME"] / "antigravity" / "conversation_summaries.db", """
        CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT);
    """)
    _database(homes["CODEX_HOME"] / "state_5.sqlite", "CREATE TABLE threads(id TEXT);")
    assert read_session_parents() == {}


def test_t3_missing_parent_reference_uses_unique_thread_owner(tmp_path, monkeypatch):
    homes = _homes(tmp_path, monkeypatch)
    _database(homes["T3CODE_HOME"] / "userdata" / "statev2.sqlite", """
        CREATE TABLE orchestration_v2_projection_subagents(
            thread_id TEXT, parent_node_id TEXT, provider_thread_id TEXT, origin TEXT
        );
        CREATE TABLE orchestration_v2_projection_nodes(
            node_id TEXT, thread_id TEXT, kind TEXT, provider_thread_id TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads(
            provider_thread_id TEXT, thread_id TEXT, owner_node_id TEXT,
            provider TEXT, payload_json TEXT
        );
        INSERT INTO orchestration_v2_projection_nodes VALUES
            ('same', 'thread-same', 'root_turn', NULL),
            ('cross', 'thread-cross', 'root_turn', NULL),
            ('ambiguous', 'thread-ambiguous', 'root_turn', NULL),
            ('invalid', 'thread-invalid', 'root_turn', NULL),
            ('direct', 'thread-direct', 'root_turn', 'direct-parent'),
            ('other-kind', 'thread-other', 'tool_call', NULL),
            ('wrong-thread', 'thread-wrong', 'root_turn', NULL);
        INSERT INTO orchestration_v2_projection_subagents VALUES
            ('thread-same', 'same', 'child-same', 'app_owned'),
            ('thread-cross', 'cross', 'child-cross', 'app_owned'),
            ('thread-ambiguous', 'ambiguous', 'child-ambiguous', 'app_owned'),
            ('thread-invalid', 'invalid', 'child-invalid', 'app_owned'),
            ('thread-direct', 'direct', 'child-direct', 'app_owned'),
            ('thread-other', 'other-kind', 'child-other', 'app_owned'),
            ('another-thread', 'wrong-thread', 'child-wrong', 'app_owned'),
            ('thread-same', 'same', 'child-native', 'provider_native');
        INSERT INTO orchestration_v2_projection_provider_threads VALUES
            ('parent-same', 'thread-same', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"same-parent"}}'),
            ('parent-cross', 'thread-cross', NULL, 'claudeAgent', '{"nativeThreadRef":{"nativeId":"cross-parent"}}'),
            ('parent-a', 'thread-ambiguous', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"parent-a"}}'),
            ('parent-b', 'thread-ambiguous', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"parent-b"}}'),
            ('parent-invalid', 'thread-invalid', NULL, 'codex', 'invalid'),
            ('direct-parent', 'thread-direct', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"direct-parent"}}'),
            ('other-parent', 'thread-direct', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"other-parent"}}'),
            ('parent-other', 'thread-other', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"other-kind"}}'),
            ('parent-wrong', 'thread-wrong', NULL, 'codex', '{"nativeThreadRef":{"nativeId":"wrong-thread"}}'),
            ('child-same', NULL, 'same', 'codex', '{"nativeThreadRef":{"nativeId":"same-child"}}'),
            ('child-cross', NULL, 'cross', 'codex', '{"nativeThreadRef":{"nativeId":"cross-child"}}'),
            ('child-ambiguous', NULL, 'ambiguous', 'codex', '{"nativeThreadRef":{"nativeId":"ambiguous-child"}}'),
            ('child-invalid', NULL, 'invalid', 'codex', '{"nativeThreadRef":{"nativeId":"invalid-child"}}'),
            ('child-direct', NULL, 'direct', 'codex', '{"nativeThreadRef":{"nativeId":"direct-child"}}'),
            ('child-other', NULL, 'other-kind', 'codex', '{"nativeThreadRef":{"nativeId":"other-child"}}'),
            ('child-wrong', NULL, 'wrong-thread', 'codex', '{"nativeThreadRef":{"nativeId":"wrong-child"}}'),
            ('child-native', NULL, 'same', 'codex', '{"nativeThreadRef":{"nativeId":"native-child"}}');
    """)
    assert read_session_parents() == {
        ('codex', 'same-child'): ('codex', 'same-parent'),
        ('codex', 'cross-child'): ('claude-code', 'cross-parent'),
        ('codex', 'direct-child'): ('codex', 'direct-parent'),
    }
