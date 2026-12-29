"""Exercise native foreground startup and the build command."""

import os
import shutil
import socket
import subprocess
from pathlib import Path

from test_background_launcher import ROOT, free_port, launcher


def test_foreground_builds_only_when_needed(launcher):
    run, project, _ = launcher
    (project / "native-server").write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
    (project / "native-server").chmod(0o755)
    port = free_port()
    for _ in range(2):
        result = subprocess.run(["bash", str(project / "launch.sh"), "--port", str(port), "--no-browser"],
                                cwd=project, env=run.env, capture_output=True, text=True, timeout=4)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["--port", str(port), "--no-reload"]
    assert (project / "builds").read_text().splitlines() == ["build"]
    assert not (project / ".venv").exists()


def test_build_script_uses_locked_release_and_allows_fetch(tmp_path):
    project = tmp_path / "checkout"
    (project / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "build_native.sh", project / "scripts")
    tools = project / "tmp/rust/bin"
    tools.mkdir(parents=True)
    cargo = tools / "cargo"
    cargo.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$AI_USAGE_TEST_OUT"\n')
    cargo.chmod(0o755)
    output = tmp_path / "args"
    env = {**os.environ, "AI_USAGE_TEST_OUT": str(output)}
    result = subprocess.run(["bash", str(project / "scripts/build_native.sh")],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text().splitlines() == [
        "build", "--locked", "--release", "--bin", "ai-usage-dashboard",
    ]
