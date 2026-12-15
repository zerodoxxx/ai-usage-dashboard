import os
from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def project(tmp_path):
    repo = tmp_path / "dashboard checkout"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    for name in ("launch.sh", "setup.sh", "scripts/dashboard_env.sh"):
        shutil.copy(ROOT / name, repo / name)
    (repo / "requirements.txt").write_text("example-package\n")
    for name in (
        "configure_artificial_analysis.py",
        "install_codex_usage_hooks.py",
        "install_claude_usage_hooks.py",
        "install_agy_usage_hooks.py",
        "codex_usage_writer.py",
        "claude_usage_writer.py",
        "agy_usage_writer.py",
    ):
        (scripts / name).touch()

    commands = tmp_path / "commands"
    commands.mkdir()
    python = commands / "python3"
    python.write_text(
        "#!/bin/bash\n"
        "if [[ $1 == -c ]]; then exit 0; fi\n"
        "if [[ $1 == -m && $2 == venv ]]; then\n"
        "  mkdir -p \"$3/bin\"\n"
        "  cp \"$0\" \"$3/bin/python\"\n"
        "  exit 0\n"
        "fi\n"
        "printf '%s\\n' \"$*\" >> \"$TEST_COMMAND_LOG\"\n"
    )
    python.chmod(0o755)
    lsof = commands / "lsof"
    lsof.write_text("#!/bin/bash\nexit 1\n")
    lsof.chmod(0o755)
    log = tmp_path / "commands.log"
    env = os.environ.copy()
    env.update(
        HOME=str(tmp_path),
        PATH=f"{commands}:{env['PATH']}",
        TEST_COMMAND_LOG=str(log),
        AI_USAGE_CONDA_BASE=str(tmp_path / "missing-conda"),
    )
    return repo, log, env


def run(repo, env, script, *args, answers=""):
    return subprocess.run(
        ["bash", str(repo / script), *args],
        input=answers,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
    )


def test_setup_declining_options_creates_isolated_environment(tmp_path):
    repo, log, env = project(tmp_path)
    result = run(repo, env, "setup.sh", answers="no\nno\nno\nno\n")
    assert result.returncode == 0, result.stderr
    assert (repo / ".venv/bin/python").exists()
    assert "simulator" in result.stdout.lower()
    assert "free" in result.stdout.lower()
    commands = log.read_text()
    assert "-m pip install" in commands
    assert "configure_artificial_analysis.py" not in commands
    assert "usage_hooks.py" not in commands
    assert "usage_writer.py" not in commands


def test_setup_accepts_simulator_and_tool_options(tmp_path):
    repo, log, env = project(tmp_path)
    result = run(repo, env, "setup.sh", answers="invalid\nYES\ny\ny\ny\ny\ny\ny\n")
    assert result.returncode == 0, result.stderr
    assert "Please answer yes or no" in result.stdout
    commands = log.read_text().splitlines()
    assert any(line.endswith("scripts/configure_artificial_analysis.py") for line in commands)
    for tool in ("codex", "claude", "agy"):
        assert any(line.endswith(f"scripts/install_{tool}_usage_hooks.py") for line in commands)
        assert any(line.endswith(f"scripts/{tool}_usage_writer.py --backfill") for line in commands)


def test_setup_rejects_unsupported_existing_python(tmp_path):
    repo, log, env = project(tmp_path)
    python = repo / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    contents = (
        "#!/bin/bash\n"
        "if [[ $1 == -c ]]; then exit 1; fi\n"
        "printf '%s\\n' \"$*\" >> \"$TEST_COMMAND_LOG\"\n"
    )
    python.write_text(contents)
    python.chmod(0o755)

    result = run(repo, env, "setup.sh", answers="yes\n")

    assert result.returncode != 0
    assert "3.12" in result.stdout + result.stderr
    assert not log.exists()
    assert python.read_text() == contents


def test_foreground_launch_uses_local_environment_and_sync_marker(tmp_path):
    repo, log, env = project(tmp_path)
    result = run(repo, env, "launch.sh", "--port", "8877", "--no-browser")
    assert result.returncode == 0, result.stderr
    assert (repo / ".venv/bin/python").exists()
    assert "run.py --port 8877 --no-reload" in log.read_text()
    first_installs = log.read_text().count("-m pip install")
    assert first_installs == 1
    result = run(repo, env, "launch.sh", "--port", "8877", "--no-browser")
    assert result.returncode == 0, result.stderr
    assert log.read_text().count("-m pip install") == first_installs
    result = run(repo, env, "launch.sh", "--port", "8877", "--no-browser", "--setup")
    assert result.returncode == 0, result.stderr
    assert log.read_text().count("-m pip install") == first_installs + 1
