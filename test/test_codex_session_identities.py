import sqlite3

from src.parsers import codex


def test_reads_only_requested_codex_identities_from_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with sqlite3.connect(tmp_path / "state_5.sqlite") as connection:
        connection.execute("CREATE TABLE threads (id TEXT, title TEXT, model TEXT)")
        connection.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)",
            [
                ("first", "  First line  \nsecond line", "  gpt-first  "),
                ("second123", " \n ", None),
                ("unrequested", "Hidden", "model"),
            ],
        )

    ids = {"first", "second123", "unknown", "' OR 1=1 --"}
    ids.update(f"missing-{index}" for index in range(1100))
    assert codex.read_codex_session_identities(ids) == {
        ("codex", "first"): {
            "id": "first", "tool": "codex", "title": "First line", "model": "gpt-first",
        },
        ("codex", "second123"): {
            "id": "second123", "tool": "codex", "title": "Codex Session second12", "model": "",
        },
    }


def test_missing_database_and_schema_return_no_identities(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert codex.read_codex_session_identities({"first"}) == {}
    assert not (tmp_path / "state_5.sqlite").exists()
    with sqlite3.connect(tmp_path / "state_5.sqlite") as connection:
        connection.execute("CREATE TABLE threads (id TEXT)")
    assert codex.read_codex_session_identities({"first"}) == {}
    assert codex.read_codex_session_identities(set()) == {}
