"""Synthetic coverage for immutable Codex retention LaunchAgent installation."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path

import pytest

from scripts.install_codex_retention import (
    InstallError,
    LAUNCH_AGENT_FILENAME,
    LAUNCH_AGENT_LABEL,
    RETENTION_DAYS,
    RUN_INTERVAL_SECONDS,
    SAFE_CODEX_VERSION,
    _database_path,
    install_codex_retention,
)
from scripts.maintenance_store import LEGACY_DB_RELATIVE_PATH


def _fake_codex(path: Path, version: str = SAFE_CODEX_VERSION) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' 'codex-cli {version}'\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def test_installs_frozen_payload_and_idempotent_launch_agent(tmp_path: Path) -> None:
    codex_home = tmp_path / "Codex Home"
    codex_home.mkdir()
    launch_agents = tmp_path / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)
    unrelated = launch_agents / "org.example.keep.plist"
    unrelated.write_bytes(plistlib.dumps({"Label": "org.example.keep", "RunAtLoad": True}))
    codex = _fake_codex(tmp_path / "codex")
    database = tmp_path / "shared usage" / "token_usage.db"

    installed = install_codex_retention(
        codex_home=codex_home,
        launch_agents_dir=launch_agents,
        database_path=database,
        codex_executable=codex,
    )

    assert installed.changed
    assert installed.artifact_directory.is_dir()
    assert installed.retention_script.is_file()
    assert (installed.artifact_directory / "scripts/backup_usage_db.py").is_file()
    assert (installed.artifact_directory / "scripts/maintenance_store.py").is_file()
    assert not (installed.artifact_directory / "src").exists()
    assert installed.retention_script.stat().st_mode & 0o222 == 0
    assert installed.launch_agent_path.name == LAUNCH_AGENT_FILENAME
    assert unrelated.read_bytes() == plistlib.dumps({"Label": "org.example.keep", "RunAtLoad": True})
    document = plistlib.loads(installed.launch_agent_path.read_bytes())
    assert document["Label"] == LAUNCH_AGENT_LABEL
    assert document["StartInterval"] == RUN_INTERVAL_SECONDS == 900
    assert document["RunAtLoad"] is True
    assert document["StandardOutPath"] == os.devnull
    arguments = document["ProgramArguments"]
    assert arguments[arguments.index("--days") + 1] == str(RETENTION_DAYS)
    assert arguments[arguments.index("--db") + 1] == str(database)
    assert arguments[arguments.index("--codex-version") + 1] == SAFE_CODEX_VERSION
    assert arguments[arguments.index("--codex-cli") + 1] == str(codex.resolve())
    assert arguments[arguments.index("--log-file") + 1] == str(codex_home / "usage-retention" / "retention.log")

    second = install_codex_retention(
        codex_home=codex_home,
        launch_agents_dir=launch_agents,
        database_path=database,
        codex_executable=codex,
    )

    assert not second.changed
    assert second.backup_path is None
    assert second.artifact_directory == installed.artifact_directory


def test_rejects_codex_version_without_writing_a_job(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    codex = _fake_codex(tmp_path / "codex", "0.160.0")

    with pytest.raises(InstallError, match="must match exactly"):
        install_codex_retention(
            codex_home=codex_home,
            launch_agents_dir=launch_agents,
            codex_executable=codex,
        )

    assert not (launch_agents / LAUNCH_AGENT_FILENAME).exists()
    assert not (codex_home / "usage-retention").exists()


def test_installer_resolves_default_shared_database_into_plist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.delenv("AI_USAGE_DB_PATH", raising=False)
    codex_home = tmp_path / "Codex Home"
    codex_home.mkdir()
    launch_agents = tmp_path / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)
    codex = _fake_codex(tmp_path / "codex")

    installed = install_codex_retention(
        codex_home=codex_home,
        launch_agents_dir=launch_agents,
        codex_executable=codex,
    )

    expected = user_home / ".local" / "share" / "ai-usage" / "usage.db"
    document = plistlib.loads(installed.launch_agent_path.read_bytes())
    assert _database_path(None) == expected
    assert document["ProgramArguments"][document["ProgramArguments"].index("--db") + 1] == str(expected)
    assert "--no-backup" not in document["ProgramArguments"]

    without_backup = install_codex_retention(
        codex_home=codex_home,
        launch_agents_dir=launch_agents,
        codex_executable=codex,
        backup_database=False,
    )
    document = plistlib.loads(without_backup.launch_agent_path.read_bytes())
    assert "--no-backup" in document["ProgramArguments"]


def test_installer_refuses_frozen_legacy_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(user_home / LEGACY_DB_RELATIVE_PATH))

    with pytest.raises(InstallError, match="frozen legacy"):
        _database_path(None)


def test_refuses_to_replace_an_unrelated_existing_launch_agent(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    target = launch_agents / LAUNCH_AGENT_FILENAME
    target.write_bytes(plistlib.dumps({
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": ["/usr/bin/other-job"],
        "Sentinel": "preserve",
    }))
    original = target.read_bytes()
    codex = _fake_codex(tmp_path / "codex")

    with pytest.raises(InstallError, match="unrelated LaunchAgent"):
        install_codex_retention(
            codex_home=codex_home,
            launch_agents_dir=launch_agents,
            codex_executable=codex,
        )

    assert target.read_bytes() == original


def test_writes_timestamped_backup_for_its_own_job_update(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    launch_agents = tmp_path / "LaunchAgents"
    launch_agents.mkdir()
    target = launch_agents / LAUNCH_AGENT_FILENAME
    target.write_bytes(plistlib.dumps({
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": ["/usr/local/bin/python3", "/old/codex_retention.py"],
        "CustomKeepAliveSetting": "preserved",
    }))
    codex = _fake_codex(tmp_path / "codex")

    installed = install_codex_retention(
        codex_home=codex_home,
        launch_agents_dir=launch_agents,
        codex_executable=codex,
    )

    assert installed.backup_path is not None
    assert installed.backup_path.read_bytes() != target.read_bytes()
    document = plistlib.loads(target.read_bytes())
    assert document["CustomKeepAliveSetting"] == "preserved"
    assert document["ProgramArguments"] != ["/usr/local/bin/python3", "/old/codex_retention.py"]


def test_retention_runtime_runs_without_dashboard_python_package(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import sys

    source = Path(__file__).resolve().parents[1]
    root = tmp_path / 'runtime'
    (root / 'scripts').mkdir(parents=True)
    for name in ('codex_retention.py', 'backup_usage_db.py', 'maintenance_store.py'):
        path = source / 'scripts' / name
        if path.exists():
            shutil.copy2(path, root / 'scripts' / name)
    result = subprocess.run([sys.executable, '-I', str(root / 'scripts/codex_retention.py'), '--help'], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert '--apply' in result.stdout
