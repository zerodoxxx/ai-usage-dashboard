"""Tests for frozen Codex usage publisher deployment and hook merging."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from scripts import install_codex_usage_hooks as installer


def _make_source_tree(root: Path, publisher_value: str = "v1") -> Path:
    scripts = root / "scripts"
    src = root / "src"
    parsers = src / "parsers"
    scripts.mkdir(parents=True)
    parsers.mkdir(parents=True)

    (scripts / "codex_usage_writer.py").write_text(
        "from __future__ import annotations\n"
        "import argparse\n"
        "from pathlib import Path\n"
        "import sys\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from src.usage_store import VALUE\n"
        "from src.parsers.codex import MARKER\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--db')\n"
        "parser.add_argument('--deadline-seconds')\n"
        "args = parser.parse_args()\n"
        "if args.db:\n"
        "    print('{}')\n"
        f"VALUE_MARKER = {publisher_value!r}\n"
        "if args.db:\n"
        "    print(f'marker={VALUE_MARKER}', file=sys.stderr)\n",
        encoding="utf-8",
    )
    (src / "__init__.py").write_text("", encoding="utf-8")
    (src / "usage_store.py").write_text("VALUE = 'store'\n", encoding="utf-8")
    (parsers / "__init__.py").write_text("", encoding="utf-8")
    (parsers / "codex.py").write_text("MARKER = 'parser'\n", encoding="utf-8")
    (parsers / "contracts.py").write_text("CONTRACT = True\n", encoding="utf-8")
    (src / "pricing_data.json").write_text('{"catalog": []}\n', encoding="utf-8")

    # These files must never enter a trusted user-level hook payload.
    (src / "config.json").write_text('{"private_config": true}\n', encoding="utf-8")
    (src / "credentials.json").write_text('{"secret": "no"}\n', encoding="utf-8")
    database = src / "usage.db"
    database.write_bytes(b"database")
    log = src / "debug.log"
    log.write_text("private log\n", encoding="utf-8")
    tests = src / "tests"
    tests.mkdir()
    (tests / "test_writer.py").write_text("test only\n", encoding="utf-8")
    pycache = src / "__pycache__"
    pycache.mkdir()
    (pycache / "module.pyc").write_bytes(b"compiled")
    return root


def _read_hooks(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _publisher_commands(document: dict, event: str, target: Path) -> list[str]:
    commands: list[str] = []
    for group in document["hooks"][event]:
        for hook in group.get("hooks", []):
            if str(target) in shlex.split(hook.get("command", "")):
                commands.append(hook["command"])
    return commands


def _run_stored_command(command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_installs_frozen_payload_merges_existing_hooks_and_quotes_paths(
    tmp_path: Path,
) -> None:
    source = _make_source_tree(tmp_path / "dashboard repo with spaces")
    codex_home = tmp_path / "Codex Home with spaces"
    codex_home.mkdir()
    database = tmp_path / "AGY Data" / "token usage.db"
    database.parent.mkdir()
    database.write_bytes(b"test database must not be opened")

    original = {
        "description": "Keep this metadata",
        "other_top_level": {"retained": True},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [{"type": "command", "command": "keep-existing"}],
                }
            ],
            "Stop": [
                {"hooks": [{"type": "command", "command": "existing-stop"}]}
            ],
        },
    }
    hooks_file = codex_home / "hooks.json"
    original_text = json.dumps(original, indent=2) + "\n"
    hooks_file.write_text(original_text, encoding="utf-8")

    result = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )

    assert result.changed is True
    assert result.hooks_changed is True
    assert result.install_directory == codex_home / "usage-publisher"
    assert database.read_bytes() == b"test database must not be opened"
    assert result.backup_file is not None
    assert result.backup_file.name.startswith("hooks.json.")
    assert result.backup_file.name.endswith(".bak")
    assert result.backup_file.read_text(encoding="utf-8") == original_text

    installed = result.install_directory
    artifact = result.artifact_directory
    installed_script = result.publisher_script
    launcher = installed / installer.LAUNCHER_NAME
    current_link = installed / "current"
    assert launcher.is_file()
    assert current_link.is_symlink()
    assert current_link.resolve() == artifact.resolve()
    assert installed_script.is_relative_to(installed / "releases")
    assert installed_script.read_text(encoding="utf-8") == (
        source / "scripts/codex_usage_writer.py"
    ).read_text(encoding="utf-8")
    assert (artifact / "src/__init__.py").is_file()
    assert (artifact / "src/usage_store.py").is_file()
    assert (artifact / "src/parsers/codex.py").is_file()
    assert (artifact / "src/parsers/contracts.py").is_file()
    assert (artifact / "src/pricing_data.json").is_file()
    for excluded in (
        "src/config.json",
        "src/credentials.json",
        "src/usage.db",
        "src/debug.log",
        "src/tests/test_writer.py",
        "src/__pycache__/module.pyc",
    ):
        assert not (artifact / excluded).exists()

    document = _read_hooks(hooks_file)
    assert "CODEX_USAGE_PUBLISHER_SHA256" not in hooks_file.read_text(encoding="utf-8")
    assert document["description"] == original["description"]
    assert document["other_top_level"] == original["other_top_level"]
    assert document["hooks"]["PreToolUse"] == original["hooks"]["PreToolUse"]
    assert any(
        hook["command"] == "existing-stop"
        for group in document["hooks"]["Stop"]
        for hook in group["hooks"]
    )

    resolved_python = Path(os.path.abspath(sys.executable))
    for event in ("Stop", "SubagentStop", "Interrupt", "SessionEnd"):
        commands = _publisher_commands(document, event, launcher)
        assert len(commands) == 1
        parts = shlex.split(commands[0])
        assert parts[0] == "PYTHONDONTWRITEBYTECODE=1"
        assert parts[1] == str(resolved_python)
        assert parts[2] == str(launcher)
        assert parts[3:] == [
            "--db", str(database.resolve()), "--deadline-seconds",
            "2.5" if event in ("Interrupt", "SessionEnd") else "25",
        ]
        publisher_hook = next(
            hook
            for group in document["hooks"][event]
            for hook in group["hooks"]
            if hook.get("command") == commands[0]
        )
        assert publisher_hook["timeout"] == (
            3
            if event in ("Interrupt", "SessionEnd")
            else installer.HOOK_TIMEOUT_SECONDS
        )
        # Regression: Codex kills async hook children before they finish, so the
        # live publisher must be a synchronous hook.
        assert publisher_hook["async"] is False

    # Exercise the actual stored shell command from hooks.json.
    stop_command = _publisher_commands(document, "Stop", launcher)[0]
    executed = _run_stored_command(stop_command, cwd=tmp_path)
    assert executed.returncode == 0, executed.stderr
    assert executed.stdout.strip() == "{}"
    assert "marker=v1" in executed.stderr


def test_install_is_idempotent_without_rewriting_hooks_or_making_backups(
    tmp_path: Path,
) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    database = tmp_path / "agy db" / "token usage.db"

    first = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    first_bytes = first.hooks_file.read_bytes()
    backups_after_first = list(codex_home.glob("hooks.json.*.bak"))
    assert first.backup_file is None

    second = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )

    assert first.hooks_changed is True
    assert second.changed is False
    assert second.hooks_changed is False
    assert second.backup_file is None
    assert second.hooks_file.read_bytes() == first_bytes
    assert list(codex_home.glob("hooks.json.*.bak")) == backups_after_first
    document = _read_hooks(second.hooks_file)
    launcher = second.install_directory / installer.LAUNCHER_NAME
    for event in installer.HOOK_EVENTS:
        commands = _publisher_commands(
            document,
            event,
            launcher,
        )
        assert len(commands) == 1


def test_environment_database_default_and_explicit_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    configured_database = tmp_path / "configured AGY db" / "usage.db"
    explicit_database = tmp_path / "explicit AGY db" / "usage.db"
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(configured_database))

    first = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        python_interpreter=sys.executable,
    )
    first_document = _read_hooks(first.hooks_file)
    first_command = _publisher_commands(
        first_document,
        "Stop",
        first.install_directory / installer.LAUNCHER_NAME,
    )[0]
    parts = shlex.split(first_command)
    assert parts[parts.index("--db") + 1] == str(configured_database.resolve())

    second = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=explicit_database,
        python_interpreter=sys.executable,
    )
    assert second.hooks_changed is True
    second_document = _read_hooks(second.hooks_file)
    commands = _publisher_commands(
        second_document,
        "Stop",
        second.install_directory / installer.LAUNCHER_NAME,
    )
    assert len(commands) == 1
    parts = shlex.split(commands[0])
    assert parts[parts.index("--db") + 1] == str(explicit_database.resolve())


def test_source_update_switches_current_atomically_and_keeps_hooks_byte_stable(
    tmp_path: Path,
) -> None:
    source = _make_source_tree(tmp_path / "repo with spaces", publisher_value="v1")
    codex_home = tmp_path / "codex home with spaces"
    database = tmp_path / "agy db with spaces" / "usage.db"
    first = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    launcher = first.install_directory / installer.LAUNCHER_NAME
    old_release = first.artifact_directory
    old_script = first.publisher_script
    old_hooks_bytes = first.hooks_file.read_bytes()
    old_command = _publisher_commands(
        _read_hooks(first.hooks_file), "Stop", launcher
    )[0]

    before_upgrade = _run_stored_command(old_command, cwd=tmp_path)
    assert before_upgrade.returncode == 0, before_upgrade.stderr
    assert before_upgrade.stdout.strip() == "{}"
    assert "marker=v1" in before_upgrade.stderr

    writer = source / "scripts/codex_usage_writer.py"
    writer.write_text(
        writer.read_text(encoding="utf-8").replace("'v1'", "'v2'"),
        encoding="utf-8",
    )

    second = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    commands = _publisher_commands(
        _read_hooks(second.hooks_file), "Stop", launcher
    )

    assert second.changed is True
    assert second.hooks_changed is False
    assert second.backup_file is None
    assert second.hooks_file.read_bytes() == old_hooks_bytes
    assert second.artifact_directory != old_release
    assert second.publisher_script == second.artifact_directory / installer.PUBLISHER_RELATIVE_PATH
    assert old_release.is_dir()
    assert old_script.is_file()
    assert (second.install_directory / "current").resolve() == second.artifact_directory.resolve()
    assert len(commands) == 1
    assert commands[0] == old_command

    after_upgrade = _run_stored_command(commands[0], cwd=tmp_path)
    assert after_upgrade.returncode == 0, after_upgrade.stderr
    assert after_upgrade.stdout.strip() == "{}"
    assert "marker=v2" in after_upgrade.stderr


def test_failed_hooks_update_restores_previous_artifact_and_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _make_source_tree(tmp_path / "repo", publisher_value="v1")
    codex_home = tmp_path / "codex home"
    database = tmp_path / "agy db" / "token usage.db"
    other_database = tmp_path / "agy db" / "other usage.db"
    database.parent.mkdir()
    database.write_bytes(b"unchanged")

    first = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    old_release = first.artifact_directory
    old_script = first.publisher_script
    old_contents = old_script.read_bytes()
    old_config = first.hooks_file.read_bytes()
    launcher = first.install_directory / installer.LAUNCHER_NAME
    stored_command = _publisher_commands(_read_hooks(first.hooks_file), "Stop", launcher)[0]

    (source / "scripts/codex_usage_writer.py").write_text(
        (source / "scripts/codex_usage_writer.py")
        .read_text(encoding="utf-8")
        .replace("'v1'", "'v2'"),
        encoding="utf-8",
    )

    def fail_config_replace(*_args, **_kwargs):
        raise OSError("simulated atomic hooks replacement failure")

    monkeypatch.setattr(installer, "_write_hooks_file_atomic", fail_config_replace)
    with pytest.raises(OSError, match="simulated atomic hooks replacement failure"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=other_database,
            python_interpreter=sys.executable,
        )

    assert old_script.read_bytes() == old_contents
    assert (first.install_directory / "current").resolve() == old_release.resolve()
    assert list((first.install_directory / "releases").iterdir()) == [old_release]
    assert first.hooks_file.read_bytes() == old_config
    assert not list(codex_home.glob(".usage-publisher.stage-*"))
    assert not list(codex_home.glob(".usage-publisher.previous-*"))
    assert not list(first.install_directory.glob(".current.tmp-*"))
    assert not list(first.install_directory.glob(".launch.py.tmp-*"))

    still_v1 = _run_stored_command(stored_command, cwd=tmp_path)
    assert still_v1.returncode == 0, still_v1.stderr
    assert "marker=v1" in still_v1.stderr


def test_failed_current_switch_rolls_back_new_release_and_preserves_v1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _make_source_tree(tmp_path / "repo with spaces", publisher_value="v1")
    codex_home = tmp_path / "codex home with spaces"
    database = tmp_path / "agy db" / "token usage.db"
    first = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    old_release = first.artifact_directory
    old_hooks = first.hooks_file.read_bytes()
    launcher = first.install_directory / installer.LAUNCHER_NAME
    stored_command = _publisher_commands(_read_hooks(first.hooks_file), "Stop", launcher)[0]

    (source / "scripts/codex_usage_writer.py").write_text(
        (source / "scripts/codex_usage_writer.py")
        .read_text(encoding="utf-8")
        .replace("'v1'", "'v2'"),
        encoding="utf-8",
    )

    real_replace = os.replace

    def fail_on_current_replace(src, dst):
        if Path(dst) == first.install_directory / "current":
            raise OSError("simulated current symlink replacement failure")
        return real_replace(src, dst)

    monkeypatch.setattr(installer.os, "replace", fail_on_current_replace)
    with pytest.raises(OSError, match="simulated current symlink replacement failure"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=database,
            python_interpreter=sys.executable,
        )

    assert (first.install_directory / "current").resolve() == old_release.resolve()
    assert list((first.install_directory / "releases").iterdir()) == [old_release]
    assert first.hooks_file.read_bytes() == old_hooks
    assert not list(first.install_directory.glob(".current.tmp-*"))
    still_v1 = _run_stored_command(stored_command, cwd=tmp_path)
    assert still_v1.returncode == 0, still_v1.stderr
    assert "marker=v1" in still_v1.stderr


def test_missing_publisher_fails_without_partial_config_or_package(
    tmp_path: Path,
) -> None:
    source = tmp_path / "incomplete repo"
    (source / "src").mkdir(parents=True)
    (source / "src/__init__.py").write_text("", encoding="utf-8")
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()
    hooks_file = codex_home / "hooks.json"
    original = '{"hooks":{"PreToolUse":[]}}\n'
    hooks_file.write_text(original, encoding="utf-8")

    with pytest.raises(installer.InstallError, match="Publisher script is missing"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=tmp_path / "db" / "usage.db",
            python_interpreter=sys.executable,
        )

    assert hooks_file.read_text(encoding="utf-8") == original
    assert not (codex_home / "usage-publisher").exists()
    assert not list(codex_home.glob(".usage-publisher.stage-*"))


def test_invalid_existing_hooks_json_is_left_untouched(tmp_path: Path) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()
    hooks_file = codex_home / "hooks.json"
    original = "{ malformed\n"
    hooks_file.write_text(original, encoding="utf-8")

    with pytest.raises(installer.InstallError, match="not valid JSON"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=tmp_path / "db" / "usage.db",
            python_interpreter=sys.executable,
        )

    assert hooks_file.read_text(encoding="utf-8") == original
    assert not (codex_home / "usage-publisher").exists()


def test_current_repository_payload_stages_without_touching_database(
    tmp_path: Path,
) -> None:
    source = Path(__file__).resolve().parents[1]
    codex_home = tmp_path / "Codex home with spaces"
    database = tmp_path / "AGY database" / "token usage.db"

    result = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )

    assert result.publisher_script.is_file()
    assert database.exists() is False
    assert not list(result.artifact_directory.rglob("__pycache__"))
    assert not list(result.artifact_directory.rglob("test_*.py"))
    assert (result.artifact_directory / "src/usage_store.py").is_file()
    assert (result.artifact_directory / "src/parsers/codex.py").is_file()


def test_default_database_is_the_tool_neutral_store_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.usage_store import DEFAULT_DB_RELATIVE_PATH

    monkeypatch.delenv("AI_USAGE_DB_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = Path.home() / DEFAULT_DB_RELATIVE_PATH
    assert installer._default_database_path() == expected
    result = installer.install_codex_usage_hooks(
        source_root=_make_source_tree(tmp_path / "repo"),
        codex_home=tmp_path / "codex home",
        python_interpreter=sys.executable,
    )
    command = _publisher_commands(
        _read_hooks(result.hooks_file),
        "Stop",
        result.install_directory / installer.LAUNCHER_NAME,
    )[0]
    parts = shlex.split(command)
    assert parts[parts.index("--db") + 1] == str(expected.resolve())


def test_migrates_legacy_digest_pinned_hooks_replaces_duplicates_and_preserves_config(
    tmp_path: Path,
) -> None:
    source = _make_source_tree(tmp_path / "repo with spaces", publisher_value="v1")
    codex_home = tmp_path / "codex home with spaces"
    codex_home.mkdir()
    database = tmp_path / "agy db" / "token usage.db"
    venv_bin = tmp_path / "legacy venv" / "bin"
    venv_bin.mkdir(parents=True)
    legacy_python = venv_bin / "python"
    legacy_python.symlink_to(sys.executable)

    install_dir = codex_home / "usage-publisher"
    legacy_release = install_dir / "releases" / ("a" * 64)
    (legacy_release / "scripts").mkdir(parents=True)
    legacy_script = legacy_release / "scripts" / "codex_usage_writer.py"
    legacy_script.write_text("# legacy\n", encoding="utf-8")

    legacy_cmd = shlex.join([
        "PYTHONDONTWRITEBYTECODE=1",
        f"CODEX_USAGE_PUBLISHER_SHA256={'a' * 64}",
        str(legacy_python),
        str(legacy_script),
        "--db",
        str(database),
        "--deadline-seconds",
        "25",
    ])
    duplicate_legacy_cmd = shlex.join([
        "PYTHONDONTWRITEBYTECODE=1",
        f"CODEX_USAGE_PUBLISHER_SHA256={'b' * 64}",
        str(legacy_python),
        str(install_dir / "releases" / ("b" * 64) / "scripts" / "codex_usage_writer.py"),
        "--db",
        str(database),
        "--deadline-seconds",
        "25",
    ])

    hooks_file = codex_home / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "custom_top": {"keep": 1},
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "keep"}]}],
                    "Stop": [
                        {
                            "matcher": "custom",
                            "hooks": [
                                {"type": "command", "command": legacy_cmd},
                                {"type": "command", "command": "unrelated-stop"},
                            ],
                        },
                        {"hooks": [{"type": "command", "command": duplicate_legacy_cmd}]},
                    ],
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    result = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
    )

    assert result.changed is True
    assert result.hooks_changed is True
    assert result.backup_file is not None
    doc = _read_hooks(hooks_file)
    assert doc["custom_top"] == {"keep": 1}
    assert doc["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "keep"}]}
    ]
    assert "CODEX_USAGE_PUBLISHER_SHA256" not in hooks_file.read_text(encoding="utf-8")
    assert any(
        group.get("matcher") == "custom"
        and group["hooks"] == [{"type": "command", "command": "unrelated-stop"}]
        for group in doc["hooks"]["Stop"]
    )

    launcher = result.install_directory / installer.LAUNCHER_NAME
    for event in installer.HOOK_EVENTS:
        commands = _publisher_commands(doc, event, launcher)
        assert len(commands) == 1
        parts = shlex.split(commands[0])
        assert parts[1] == str(Path(os.path.abspath(legacy_python)))
        assert parts[2] == str(launcher)

    executed = _run_stored_command(_publisher_commands(doc, "Stop", launcher)[0], cwd=tmp_path)
    assert executed.returncode == 0, executed.stderr
    assert "marker=v1" in executed.stderr


def _make_venv_python(venv_dir: Path, name: str = "python") -> Path:
    python_path = venv_dir / "bin" / name
    python_path.parent.mkdir(parents=True)
    python_path.symlink_to(sys.executable)
    return python_path


def test_interpreter_drift_preserves_pinned_venv_and_explicit_python_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_source_tree(tmp_path / "repo with spaces", publisher_value="v1")
    codex_home = tmp_path / "codex home with spaces"
    database = tmp_path / "agy db" / "usage.db"
    venv_a = _make_venv_python(tmp_path / "venv A")
    venv_b = _make_venv_python(tmp_path / "venv B", name="my-interpreter")
    base_args = [
        "--repo-root", str(source),
        "--codex-home", str(codex_home),
        "--db", str(database),
    ]

    monkeypatch.setattr(installer.sys, "executable", str(venv_a))
    assert installer.main(base_args) == 0
    assert "Review and trust the exact definitions with /hooks in Codex CLI." in capsys.readouterr().out

    hooks_file = codex_home / "hooks.json"
    first_bytes = hooks_file.read_bytes()
    launcher = codex_home / "usage-publisher" / installer.LAUNCHER_NAME
    stop_parts = shlex.split(_publisher_commands(_read_hooks(hooks_file), "Stop", launcher)[0])
    assert stop_parts[1] == str(Path(os.path.abspath(venv_a)))

    # Simulate running CLI from another Python interpreter without --python (drift) + source update.
    writer = source / "scripts/codex_usage_writer.py"
    writer.write_text(
        writer.read_text(encoding="utf-8").replace("'v1'", "'v2'"),
        encoding="utf-8",
    )
    monkeypatch.setattr(installer.sys, "executable", str(venv_b))
    executed_binaries: list[Path] = []
    real_run = installer.subprocess.run

    def spy_run(cmd, *args, **kwargs):
        executed_binaries.append(Path(cmd[0]))
        return real_run(cmd, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(installer.subprocess, "run", spy_run)
        assert installer.main(base_args) == 0
    assert executed_binaries
    assert all(binary == Path(os.path.abspath(venv_b)) for binary in executed_binaries)
    assert Path(os.path.abspath(venv_a)) not in executed_binaries
    assert "Review and trust" not in capsys.readouterr().out
    assert hooks_file.read_bytes() == first_bytes

    # Explicit --python overrides the previously pinned interpreter (even with custom basename).
    assert installer.main([*base_args, "--python", str(venv_b)]) == 0
    assert "Review and trust the exact definitions with /hooks in Codex CLI." in capsys.readouterr().out
    stop_parts = shlex.split(_publisher_commands(_read_hooks(hooks_file), "Stop", launcher)[0])
    assert stop_parts[1] == str(Path(os.path.abspath(venv_b)))

    # Reinstalling (with explicit --python or under drifted sys.executable) leaves a single handler and does not rewrite hooks.
    no_op_bytes = hooks_file.read_bytes()
    assert installer.main([*base_args, "--python", str(venv_b)]) == 0
    reinstall_out = capsys.readouterr().out
    assert "Review and trust" not in reinstall_out
    assert "already up to date" in reinstall_out
    assert hooks_file.read_bytes() == no_op_bytes
    for event in installer.HOOK_EVENTS:
        assert len(_publisher_commands(_read_hooks(hooks_file), event, launcher)) == 1

    monkeypatch.setattr(installer.sys, "executable", str(venv_a))
    assert installer.main(base_args) == 0
    noop_out = capsys.readouterr().out
    assert "Review and trust" not in noop_out
    assert "already up to date" in noop_out
    assert hooks_file.read_bytes() == no_op_bytes
    for event in installer.HOOK_EVENTS:
        assert len(_publisher_commands(_read_hooks(hooks_file), event, launcher)) == 1

    # Explicit --python also replaces a custom-named pinned handler without duplicating it.
    assert installer.main([*base_args, "--python", str(venv_a)]) == 0
    capsys.readouterr()
    for event in installer.HOOK_EVENTS:
        commands = _publisher_commands(_read_hooks(hooks_file), event, launcher)
        assert len(commands) == 1
        assert shlex.split(commands[0])[1] == str(Path(os.path.abspath(venv_a)))


def test_invalid_pinned_interpreter_fails_early_and_repairs_with_explicit_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_source_tree(tmp_path / "repo with spaces", publisher_value="v1")
    codex_home = tmp_path / "codex home with spaces"
    database = tmp_path / "agy db" / "usage.db"
    venv_a = _make_venv_python(tmp_path / "venv A")
    venv_b = _make_venv_python(tmp_path / "venv B")
    base_args = [
        "--repo-root", str(source),
        "--codex-home", str(codex_home),
        "--db", str(database),
    ]

    assert installer.main([*base_args, "--python", str(venv_a)]) == 0
    capsys.readouterr()

    hooks_file = codex_home / "hooks.json"
    install_dir = codex_home / "usage-publisher"
    launcher = install_dir / installer.LAUNCHER_NAME
    current_link = install_dir / "current"
    original_hooks_bytes = hooks_file.read_bytes()
    original_target = os.readlink(current_link)
    original_releases = list((install_dir / "releases").iterdir())

    # Break the pinned venv symlink and update source; repair must not happen silently.
    venv_a.unlink()
    writer = source / "scripts/codex_usage_writer.py"
    writer.write_text(
        writer.read_text(encoding="utf-8").replace("'v1'", "'v2'"),
        encoding="utf-8",
    )
    monkeypatch.setattr(installer.sys, "executable", str(venv_b))

    assert installer.main(base_args) == 1
    assert "--python" in capsys.readouterr().err
    assert hooks_file.read_bytes() == original_hooks_bytes
    assert os.readlink(current_link) == original_target
    assert list((install_dir / "releases").iterdir()) == original_releases
    assert not list(codex_home.glob(".usage-publisher.stage-*"))

    # Explicit --python repairs the pin and finishes the rollout.
    assert installer.main([*base_args, "--python", str(venv_b)]) == 0
    capsys.readouterr()
    assert os.readlink(current_link) != original_target
    stop_cmd = _publisher_commands(_read_hooks(hooks_file), "Stop", launcher)[0]
    assert shlex.split(stop_cmd)[1] == str(Path(os.path.abspath(venv_b)))
    executed = _run_stored_command(stop_cmd, cwd=tmp_path)
    assert executed.returncode == 0, executed.stderr
    assert "marker=v2" in executed.stderr


@pytest.mark.parametrize(
    "build_command",
    [
        lambda tool, launcher: f"sh -c 'true {shlex.quote(str(launcher))}'",
        lambda tool, launcher: shlex.join([str(tool), str(launcher)]),
        lambda tool, launcher: shlex.join([str(tool), "--target", str(launcher)]),
        lambda tool, launcher: shlex.join([sys.executable, "-c", "pass", str(launcher)]),
        lambda tool, launcher: shlex.join(["PYTHONDONTWRITEBYTECODE=1", str(tool), str(launcher)]),
        lambda tool, launcher: shlex.join(["PYTHONDONTWRITEBYTECODE=1", str(tool), str(launcher), "--db", "/tmp/db"]),
    ],
)
def test_unrelated_commands_mentioning_launcher_do_not_infer_pin_or_execute(
    tmp_path: Path,
    build_command,
) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()
    database = tmp_path / "agy db" / "usage.db"
    launcher = codex_home / "usage-publisher" / installer.LAUNCHER_NAME

    marker = tmp_path / "executed.marker"
    tool = tmp_path / "probe_tool"
    tool.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n", encoding="utf-8")
    tool.chmod(0o755)
    unrelated_command = build_command(tool, launcher)

    hooks_file = codex_home / "hooks.json"
    hooks_file.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": unrelated_command}]}]}}),
        encoding="utf-8",
    )

    installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
    )

    assert not marker.exists()
    stop_commands = [
        hook["command"]
        for group in _read_hooks(hooks_file)["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert unrelated_command in stop_commands
    managed = [cmd for cmd in stop_commands if cmd != unrelated_command]
    assert len(managed) == 1
    parts = shlex.split(managed[0])
    assert parts[1] == str(Path(os.path.abspath(sys.executable)))
    assert parts[2] == str(launcher)


@pytest.mark.parametrize(
    ("probe_name", "build_command"),
    [
        ("python-probe", lambda probe, launcher, db: shlex.join([str(probe), str(launcher)])),
        (
            "python-probe",
            lambda probe, launcher, db: shlex.join(
                ["PYTHONDONTWRITEBYTECODE=1", str(probe), str(launcher)]
            ),
        ),
        (
            "python-probe",
            lambda probe, launcher, db: shlex.join(
                [
                    "PYTHONDONTWRITEBYTECODE=1",
                    str(probe),
                    str(launcher),
                    "--db",
                    str(db),
                    "--deadline-seconds",
                    "25",
                ]
            ),
        ),
        (
            "custom-probe",
            lambda probe, launcher, db: shlex.join(
                [
                    "PYTHONDONTWRITEBYTECODE=1",
                    str(probe),
                    str(launcher),
                    "--db",
                    str(db),
                    "--deadline-seconds",
                    "25",
                ]
            ),
        ),
    ],
)
def test_untrusted_pinned_executable_is_never_executed_and_fails_without_mutation(
    tmp_path: Path,
    probe_name: str,
    build_command,
) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()
    database = tmp_path / "agy db" / "usage.db"
    launcher = codex_home / "usage-publisher" / installer.LAUNCHER_NAME

    marker = tmp_path / "executed.marker"
    probe = tmp_path / probe_name
    probe.write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\necho '(3, 12)'\n",
        encoding="utf-8",
    )
    probe.chmod(0o755)

    hooks_file = codex_home / "hooks.json"
    original_bytes = (
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": build_command(probe, launcher, database),
                                }
                            ]
                        }
                    ]
                }
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    hooks_file.write_bytes(original_bytes)

    with pytest.raises(installer.InstallError, match="--python"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=database,
        )

    assert not marker.exists()
    assert hooks_file.read_bytes() == original_bytes
    assert not (codex_home / "usage-publisher").exists()
    assert not list(codex_home.glob(".usage-publisher.stage-*"))

    repaired = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    assert not marker.exists()
    assert repaired.hooks_changed is True
    stop_commands = _publisher_commands(_read_hooks(hooks_file), "Stop", launcher)
    assert len(stop_commands) == 1
    assert shlex.split(stop_commands[0])[1] == str(Path(os.path.abspath(sys.executable)))


def test_launcher_and_installer_reject_unsafe_paths(tmp_path: Path) -> None:
    source = _make_source_tree(tmp_path / "repo")
    codex_home = tmp_path / "codex home"
    database = tmp_path / "agy db" / "usage.db"
    result = installer.install_codex_usage_hooks(
        source_root=source,
        codex_home=codex_home,
        database_path=database,
        python_interpreter=sys.executable,
    )
    install_dir = result.install_directory
    launcher = install_dir / installer.LAUNCHER_NAME
    current_link = install_dir / "current"

    outside_dir = tmp_path / "outside"
    (outside_dir / "scripts").mkdir(parents=True)
    (outside_dir / "scripts" / "codex_usage_writer.py").write_text(
        "raise RuntimeError('should never execute')\n", encoding="utf-8"
    )
    bad_named = install_dir / "releases" / "not-a-digest"
    (bad_named / "scripts").mkdir(parents=True)
    (bad_named / "scripts" / "codex_usage_writer.py").write_text(
        "raise RuntimeError('should never execute')\n", encoding="utf-8"
    )
    two_hop = install_dir / "releases" / ("c" * 64)
    two_hop.symlink_to(result.artifact_directory)

    for target in (outside_dir, "releases/not-a-digest", f"releases/{'c' * 64}"):
        current_link.unlink()
        current_link.symlink_to(target)
        proc = subprocess.run(
            [sys.executable, str(launcher), "--db", str(database)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode != 0
        assert "should never execute" not in proc.stderr

    # Installer rejects non-symlink current path.
    current_link.unlink()
    current_link.mkdir()
    with pytest.raises(installer.InstallError, match="non-symlink"):
        installer.install_codex_usage_hooks(
            source_root=source,
            codex_home=codex_home,
            database_path=database,
            python_interpreter=sys.executable,
        )
