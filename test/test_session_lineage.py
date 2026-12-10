"""Regression coverage for the local session lineage metadata sources."""
import sqlite3
from contextlib import closing

from src.parsers import session_lineage
from src.parsers.session_lineage import read_session_parents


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
    capture_hashes = {"agent-deleted": ("a" * 64,)}

    def recover_claude_links(projects, hashes, known_children):
        assert projects == projects_dir
        assert hashes == capture_hashes
        assert known_children == {"agent-present", "claude-nested"}
        return {("claude-code", "agent-deleted"): ("claude-code", "historical-driver")}

    monkeypatch.setattr(session_lineage, "read_claude_capture_hashes", lambda: capture_hashes)
    monkeypatch.setattr(session_lineage, "recover_claude_session_parents", recover_claude_links)
    assert read_session_parents() == {
        ("antigravity", "agy-child"): ("claude-code", "claude-parent"),
        ("codex", "codex-child"): ("codex", "native-parent"),
        ("claude-code", "claude-nested"): ("antigravity", "agy-child"),
        ("claude-code", "agent-present"): ("claude-code", "native-driver"),
        ("claude-code", "agent-deleted"): ("claude-code", "historical-driver"),
    }


def test_missing_and_older_sources_are_optional(tmp_path, monkeypatch):
    homes = _homes(tmp_path, monkeypatch)
    _database(homes["GEMINI_HOME"] / "antigravity" / "conversation_summaries.db", """
        CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT);
    """)
    _database(homes["CODEX_HOME"] / "state_5.sqlite", "CREATE TABLE threads(id TEXT);")
    assert read_session_parents() == {}
