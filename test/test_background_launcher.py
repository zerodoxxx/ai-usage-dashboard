"""Exercise the detached launcher with a temporary Conda environment and server."""

from __future__ import annotations

import json
import os
import plistlib
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    any(shutil.which(command) is None for command in ("bash", "curl", "lsof", "shlock")),
    reason="launcher requires the macOS command-line tools",
)


@pytest.fixture
def launcher(tmp_path):
    project = tmp_path / "test checkout"
    project.mkdir()
    for script in ("launch.sh", "launch_background.sh"):
        shutil.copy2(ROOT / script, project)

    conda_base = tmp_path / "conda"
    env_bin = conda_base / "envs" / "ai-usage-dashboard" / "bin"
    env_bin.mkdir(parents=True)
    (env_bin / "python").symlink_to(sys.executable)

    (project / "requirements.txt").write_text("test-package==1\n", encoding="utf-8")
    pip = project / "pip"
    pip.mkdir()
    (pip / "__init__.py").touch()
    (pip / "__main__.py").write_text(
        'import os\n'
        'import time\n'
        'from pathlib import Path\n'
        'out = Path(os.environ["AI_USAGE_TEST_OUT"])\n'
        'if os.environ.get("AI_USAGE_TEST_WAIT_IN_PIP"):\n'
        '    (out / "pip-running").write_text(str(os.getpid()))\n'
        '    time.sleep(30)\n'
        'with (out / "pip.log").open("a") as log:\n'
        '    log.write(Path("requirements.txt").read_text())\n',
        encoding="utf-8",
    )
    (project / "run.py").write_text(
        dedent(
            """
            import os
            import sys
            import json
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from pathlib import Path

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200 if self.path == "/api/health" else 404)
                    self.end_headers()

            with (Path(os.environ["AI_USAGE_TEST_OUT"]) / "servers.log").open("a") as log:
                log.write(json.dumps([os.getpid(), os.environ.get("AI_USAGE_PREWARM")]) + "\\n")

            HTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
            """
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    env = {
        **os.environ,
        "AI_USAGE_CONDA_BASE": str(conda_base),
        "AI_USAGE_DASHBOARD_STATE_DIR": str(state),
        "AI_USAGE_LAUNCH_AGENTS_DIR": str(tmp_path / "LaunchAgents"),
        "DASHBOARD_NICE": "0",
        # The server runs from a copy, so the stubs record into the checkout via an absolute path.
        "AI_USAGE_TEST_OUT": str(project),
        # A unique launchd label keeps tests away from the real dashboard job.
        "AI_USAGE_LAUNCHD_LABEL": f"com.zerodoxxx.ai-usage-dashboard.test.{os.getpid()}.{tmp_path.name}",
    }
    env.pop("AI_USAGE_PREWARM", None)

    def run(*args, wait=True, **env_overrides):
        command = ["bash", str(project / "launch_background.sh"), *args]
        launch_env = {**env, **env_overrides}
        if not wait:
            return subprocess.Popen(
                command, cwd=project, env=launch_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return subprocess.run(
            command,
            cwd=project,
            env=launch_env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    run.env = env
    yield run, project, state
    run("--stop")
    for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
        subprocess.run(["launchctl", "bootout", f"{domain}/{env['AI_USAGE_LAUNCHD_LABEL']}"], capture_output=True)


def launchd_job_pid(label):
    for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
        job = subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True, text=True)
        if job.returncode == 0:
            match = re.search(r"^\s*pid = (\d+)$", job.stdout, re.MULTILINE)
            return int(match.group(1)) if match else None
    return None


def kill_terminal(shell_pid):
    """Kill the terminal like an aggressive host would: its group, session, and descendants."""
    try:
        os.killpg(shell_pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    table = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
    children = {}
    for line in table.splitlines():
        pid, ppid = map(int, line.split())
        children.setdefault(ppid, []).append(pid)
    doomed, stack = set(), [shell_pid]
    while stack:
        pid = stack.pop()
        if pid not in doomed:
            doomed.add(pid)
            stack.extend(children.get(pid, []))
    for pid in [pid for ppid in children for pid in children[ppid]]:
        try:
            if os.getsid(pid) == shell_pid:
                doomed.add(pid)
        except OSError:
            pass
    for pid in doomed:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_dashboard_survives_terminal_closure(launcher):
    run, project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    shell_pid, master = pty.fork()
    if shell_pid == 0:
        os.chdir(project)
        os.execvpe(
            "bash",
            ["bash", "-c", '"$@"; result=$?; printf "\\nlauncher-exit=%s\\n" "$result"; read -r _',
             "shell", "bash", str(project / "launch_background.sh"), "--port", str(port), "--no-browser"],
            run.env,
        )

    try:
        output = b""
        deadline = time.monotonic() + 20
        while not re.search(rb"launcher-exit=\d+\r?\n", output):
            remaining = deadline - time.monotonic()
            assert remaining > 0 and select.select([master], [], [], remaining)[0], output
            output += os.read(master, 4096)
        assert re.search(rb"launcher-exit=0\r?\n", output), output
        server_pid = int((state / "dashboard.pid").read_text().split()[0])

        # The server must belong to launchd, not to anything the terminal spawned.
        ppid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(server_pid)],
                                  capture_output=True, text=True).stdout)
        assert ppid == 1
        assert os.getsid(server_pid) != shell_pid
        assert os.getpgid(server_pid) != os.getpgid(shell_pid)
        assert launchd_job_pid(run.env["AI_USAGE_LAUNCHD_LABEL"]) == server_pid
        cwd = subprocess.run(["lsof", "-a", "-p", str(server_pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True).stdout
        assert f"\nn{state.resolve() / 'app'}\n" in cwd, "server should run from the snapshot copy"

        kill_terminal(shell_pid)
    finally:
        os.close(master)
        os.waitpid(shell_pid, 0)

    status = run("--status")
    assert status.returncode == 0, status.stderr
    assert f"http://127.0.0.1:{port}" in status.stdout
    assert f"PID {server_pid}" in status.stdout


def test_reuse_restart_and_sync_only_changed_requirements(launcher):
    run, project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    started = run("--port", str(port), "--no-browser")
    assert started.returncode == 0, started.stderr
    old_pid, prewarm = json.loads((project / "servers.log").read_text())
    assert prewarm == "0"

    # An installation from the previous launcher only records the PID.
    (state / "dashboard.pid").write_text(str(old_pid), encoding="utf-8")
    status = run("--status")
    assert status.returncode == 0, status.stderr
    assert f"http://127.0.0.1:{port}" in status.stdout

    reused = run("--no-browser")
    assert reused.returncode == 0, reused.stderr
    assert f"PID {old_pid}" in reused.stdout
    assert len((project / "servers.log").read_text().splitlines()) == 1
    assert (project / "pip.log").read_text().splitlines() == ["test-package==1"]

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        conflict = run("--restart", "--port", str(occupied.getsockname()[1]), "--no-browser")
    assert conflict.returncode == 1
    assert "already in use" in conflict.stderr
    assert f"PID {old_pid}" in run("--status").stdout

    restarted = run("--restart", "--no-browser", AI_USAGE_PREWARM="1")
    assert restarted.returncode == 0, restarted.stderr
    new_pid, prewarm = json.loads((project / "servers.log").read_text().splitlines()[-1])
    assert new_pid != old_pid
    assert prewarm == "1"
    assert f"http://127.0.0.1:{port}" in restarted.stdout
    assert (project / "pip.log").read_text().splitlines() == ["test-package==1"]

    (project / "requirements.txt").write_text("test-package==2\n", encoding="utf-8")
    restarted = run("--restart", "--no-browser")
    assert restarted.returncode == 0, restarted.stderr
    assert (project / "pip.log").read_text().splitlines() == ["test-package==1", "test-package==2"]

    restarted = run("--restart", "--setup", "--no-browser")
    assert restarted.returncode == 0, restarted.stderr
    assert (project / "pip.log").read_text().splitlines() == ["test-package==1", "test-package==2", "test-package==2"]


def test_stop_does_not_signal_an_unrelated_pid(launcher):
    run, _project, state = launcher
    state.mkdir()
    with subprocess.Popen(["sleep", "30"]) as sleeper:
        try:
            (state / "dashboard.pid").write_text(f"{sleeper.pid} 8765\n", encoding="utf-8")
            result = run("--stop")
            assert result.returncode == 0, result.stderr
            assert sleeper.poll() is None
            assert not (state / "dashboard.pid").exists()
        finally:
            sleeper.terminate()


def test_stop_recovers_an_interrupted_startup(launcher):
    run, project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    start = run("--port", str(port), "--no-browser", wait=False, AI_USAGE_TEST_WAIT_IN_PIP="1")
    try:
        deadline = time.monotonic() + 5
        child_marker = project / "pip-running"
        while not child_marker.exists() and start.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        pip_pid = child_marker.read_text()
    finally:
        start.terminate()
        start.wait(timeout=5)

    result = run("--stop")
    assert result.returncode == 0, result.stderr
    assert not (state / "dashboard.pid").exists()
    assert subprocess.run(["ps", "-p", pip_pid], capture_output=True).returncode != 0


def start_instance(run):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    result = run("--port", str(port), "--no-browser")
    assert result.returncode == 0, result.stderr
    return port


def test_job_is_an_always_on_launch_agent(launcher):
    run, _project, state = launcher
    label = run.env["AI_USAGE_LAUNCHD_LABEL"]
    start_instance(run)

    plist_file = Path(run.env["AI_USAGE_LAUNCH_AGENTS_DIR"]) / f"{label}.plist"
    assert not (state / "dashboard.plist").exists()
    plist = plistlib.loads(plist_file.read_bytes())
    assert plist["KeepAlive"] is True
    assert plist["RunAtLoad"] is True
    assert {"PATH", "HOME"} <= set(plist["EnvironmentVariables"])
    loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
    assert f"path = {plist_file}" in loaded.stdout


def test_stop_unloads_the_job_and_removes_the_plist(launcher):
    run, _project, _state = launcher
    label = run.env["AI_USAGE_LAUNCHD_LABEL"]
    start_instance(run)

    result = run("--stop")
    assert result.returncode == 0, result.stderr
    assert launchd_job_pid(label) is None
    assert subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True).returncode != 0
    assert not (Path(run.env["AI_USAGE_LAUNCH_AGENTS_DIR"]) / f"{label}.plist").exists()


def test_launchd_restarts_the_server_and_status_follows(launcher):
    run, _project, _state = launcher
    label = run.env["AI_USAGE_LAUNCHD_LABEL"]
    port = start_instance(run)
    old_pid = launchd_job_pid(label)
    os.kill(old_pid, signal.SIGTERM)

    deadline = time.monotonic() + 20
    new_pid = None
    while time.monotonic() < deadline:
        new_pid = launchd_job_pid(label)
        if new_pid and new_pid != old_pid:
            health = subprocess.run(["curl", "-sf", f"http://127.0.0.1:{port}/api/health"], capture_output=True)
            if health.returncode == 0:
                break
        time.sleep(0.3)
    else:
        pytest.fail(f"launchd did not restart the server (pid {new_pid})")

    status = run("--status")
    assert status.returncode == 0, status.stderr
    assert f"PID {new_pid}" in status.stdout
