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
import venv
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    any(shutil.which(command) is None for command in ("bash", "curl", "lsof", "lsappinfo", "shlock")),
    reason="launcher requires the macOS command-line tools",
)


@pytest.fixture
def launcher(tmp_path):
    project = tmp_path / "test checkout"
    project.mkdir()
    for script in ("launch.sh", "launch_background.sh"):
        shutil.copy2(ROOT / script, project)
    (project / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "dashboard_env.sh", project / "scripts")

    conda_base = tmp_path / "conda"
    conda_env = conda_base / "envs" / "ai-usage-dashboard"
    conda_env.parent.mkdir(parents=True)
    venv.create(conda_env, with_pip=False, symlinks=True)
    framework_python = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    env_python = conda_env / "bin" / "python"
    if framework_python.is_file() and env_python.is_symlink():
        # Framework launchers re-exec with a process name the dashboard does not recognize.
        env_python.unlink()
        env_python.symlink_to(framework_python)

    (project / "requirements.txt").write_text("test-package==1\n", encoding="utf-8")
    site_packages = next((conda_env / "lib").glob("python*/site-packages"))
    pip = site_packages / "pip"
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
            import socket
            import sys
            import json
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from pathlib import Path

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200 if self.path == "/api/health" else 404)
                    self.end_headers()

            if out_dir := os.environ.get("AI_USAGE_TEST_OUT"):
                with (Path(out_dir) / "servers.log").open("a") as log:
                    log.write(json.dumps([os.getpid(), os.environ.get("AI_USAGE_PREWARM")]) + "\\n")
                (Path(out_dir) / "python-prefix").write_text(sys.prefix)

            server = HTTPServer(("127.0.0.1", int(sys.argv[2])), Handler)
            if ready_port := os.environ.get("AI_USAGE_TEST_READY_PORT"):
                with socket.create_connection(("127.0.0.1", int(ready_port)), timeout=5) as conn:
                    conn.sendall(f"{os.getpid()}\\n".encode())
            server.serve_forever()
            """
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    env = {
        **os.environ,
        "AI_USAGE_CONDA_BASE": str(conda_base),
        "AI_USAGE_DASHBOARD_STATE_DIR": str(state),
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


def launchd_job_exists(label):
    for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
        if subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True).returncode == 0:
            return True
    return False


def launchd_domain():
    uid = os.getuid()
    for domain in (f"gui/{uid}", f"user/{uid}"):
        if subprocess.run(["launchctl", "print", domain], capture_output=True).returncode == 0:
            return domain
    pytest.fail("No valid launchd domain available for legacy launchd setup")


def process_cwd(pid):
    cwd_output = subprocess.run(
        ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in cwd_output.splitlines():
        if line.startswith("n"):
            return Path(line[1:]).resolve()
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


def test_checkout_venv_is_staged_for_background_runner(launcher):
    run, project, state = launcher
    conda_base = Path(run.env.pop("AI_USAGE_CONDA_BASE"))
    shutil.move(str(conda_base / "envs" / "ai-usage-dashboard"), str(project / ".venv"))
    env_python = project / ".venv" / "bin" / "python"
    if env_python.is_symlink():
        env_python.unlink()
        env_python.symlink_to(sys._base_executable)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    started = run("--port", str(port), "--no-browser")
    assert started.returncode == 0, started.stdout + started.stderr
    assert run("--status").returncode == 0
    assert Path((project / "python-prefix").read_text()) == state / "app" / ".venv"
    assert (state / "app" / ".venv" / ".ai-usage-dashboard-requirements").read_text() == "test-package==1\n"
    assert not (project / ".venv" / ".ai-usage-dashboard-requirements").exists()
    assert run("--stop").returncode == 0
    assert run("--status").returncode != 0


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

    closed = False
    try:
        output = b""
        deadline = time.monotonic() + 20
        while not re.search(rb"launcher-exit=\d+\r?\n", output):
            remaining = deadline - time.monotonic()
            assert remaining > 0 and select.select([master], [], [], remaining)[0], output
            output += os.read(master, 4096)
        assert re.search(rb"launcher-exit=0\r?\n", output), output
        server_pid = int((state / "dashboard.pid").read_text().split()[0])

        # The server must run in its own LaunchServices BackgroundOnly app from the runtime snapshot,
        # detached from the terminal's session and process group.
        app_info = subprocess.run(
            ["lsappinfo", "info", f"#{server_pid}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert 'bundleID="com.zerodoxxx.ai-usage-dashboard.runner"' in app_info, app_info
        assert 'type="BackgroundOnly"' in app_info, app_info
        assert os.getpgid(server_pid) == server_pid
        assert os.getsid(server_pid) != shell_pid
        assert os.getpgid(server_pid) != os.getpgid(shell_pid)
        assert process_cwd(server_pid) == (state / "app").resolve()
        assert not (state / "dashboard.plist").exists()
        assert not launchd_job_exists(run.env["AI_USAGE_LAUNCHD_LABEL"])

        kill_terminal(shell_pid)
        closed = True
    finally:
        if not closed:
            kill_terminal(shell_pid)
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


def test_launch_retries_failed_initial_health_checks_quickly(launcher):
    run, project, _state = launcher
    trace = project / "readiness.log"
    bash_env = project / "readiness.sh"
    bash_env.write_text(dedent("""\
        readiness_probes=0
        readiness_failures=0
        readiness_waits=0
        lsof() {
          if [[ " $* " == *" -p "* && " $* " == *" -sTCP:LISTEN "* ]] && (( readiness_probes < 3 )); then
            readiness_probes=$((readiness_probes + 1))
            return 0
          fi
          command lsof "$@"
        }
        curl() {
          if (( readiness_failures < readiness_probes )); then
            readiness_failures=$((readiness_failures + 1))
            printf 'health\\n' >> "$AI_USAGE_TEST_READINESS_LOG"
            return 1
          fi
          printf 'real health\\n' >> "$AI_USAGE_TEST_READINESS_LOG"
          command curl "$@"
        }
        sleep() {
          if (( readiness_waits < readiness_failures )); then
            printf 'wait %s\\n' "$1" >> "$AI_USAGE_TEST_READINESS_LOG"
            readiness_waits=$((readiness_waits + 1))
            return 0
          fi
          command sleep "$@"
        }
        """), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    started = run("--port", str(port), "--no-browser", **{
        "BASH_ENV": str(bash_env),
        "AI_USAGE_TEST_READINESS_LOG": str(trace),
    })

    assert started.returncode == 0, started.stderr
    events = trace.read_text().splitlines()
    assert events.count("health") == 3
    assert "real health" in events
    initial_waits = [float(event.split()[1]) for event in events if event.startswith("wait ")]
    assert len(initial_waits) == 3
    assert max(initial_waits) <= 0.25


def test_restart_accepts_a_changed_conda_base(launcher, monkeypatch):
    run, _project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    conda_base = Path(run.env["AI_USAGE_CONDA_BASE"])
    symlinked_conda_base = conda_base.parent / "conda-symlink"
    symlinked_conda_base.symlink_to(conda_base)

    started = run("--port", str(port), "--no-browser")
    assert started.returncode == 0, started.stderr
    marker = state / "dashboard.pid"
    original_marker = marker.read_text(encoding="utf-8")
    old_pid = int(original_marker.split()[0])

    try:
        restarted = run(
            "--restart", "--port", str(port), "--no-browser", AI_USAGE_CONDA_BASE=str(symlinked_conda_base),
        )
    finally:
        # Restore the marker for fixture cleanup if a faulty restart orphaned the old server.
        if not marker.exists():
            marker.write_text(original_marker, encoding="utf-8")
    assert restarted.returncode == 0, restarted.stderr
    new_pid, recorded_port = map(int, marker.read_text(encoding="utf-8").split())
    assert new_pid != old_pid
    assert recorded_port == port
    assert f"PID {new_pid}" in restarted.stdout
    assert subprocess.run(["ps", "-p", str(old_pid)], capture_output=True).returncode != 0

    run.env["AI_USAGE_CONDA_BASE"] = str(symlinked_conda_base)
    with monkeypatch.context() as config:
        config.delitem(run.env, "AI_USAGE_CONDA_BASE")
        status = run("--status")
    assert status.returncode == 0, status.stderr
    assert f"PID {new_pid}" in status.stdout
    assert f"http://127.0.0.1:{port}" in status.stdout
    assert marker.exists()

    other_conda_base = conda_base.parent / "other-conda"
    shutil.copytree(conda_base, other_conda_base, symlinks=True)
    stopped = run("--stop", AI_USAGE_CONDA_BASE=str(other_conda_base))
    assert stopped.returncode == 0, stopped.stderr
    assert "Dashboard stopped" in stopped.stdout
    assert not marker.exists()
    assert subprocess.run(["ps", "-p", str(new_pid)], capture_output=True).returncode != 0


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


def test_legacy_launchd_instance_status_and_restart(launcher):
    run, project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    label = run.env["AI_USAGE_LAUNCHD_LABEL"]
    app_dir = state / "app"
    app_dir.mkdir(parents=True)
    shutil.copy2(project / "run.py", app_dir / "run.py")
    conda_base = Path(run.env["AI_USAGE_CONDA_BASE"])
    symlinked_conda_base = conda_base.parent / "conda-symlink"
    symlinked_conda_base.symlink_to(conda_base)
    run.env["AI_USAGE_CONDA_BASE"] = str(symlinked_conda_base)
    python_bin = symlinked_conda_base / "envs" / "ai-usage-dashboard" / "bin" / "python"
    plist_path = state / "dashboard.plist"
    domain = launchd_domain()

    try:
        with socket.socket() as ready_sock:
            ready_sock.bind(("127.0.0.1", 0))
            ready_sock.listen(1)
            ready_sock.settimeout(10)
            ready_port = ready_sock.getsockname()[1]

            plist_data = {
                "Label": label,
                "ProgramArguments": [str(python_bin), "run.py", "--port", str(port), "--no-reload"],
                "WorkingDirectory": str(app_dir),
                "StandardOutPath": str(state / "dashboard.log"),
                "StandardErrorPath": str(state / "dashboard.log"),
                "RunAtLoad": True,
                "KeepAlive": False,
                "EnvironmentVariables": {"AI_USAGE_TEST_READY_PORT": str(ready_port)},
            }
            plist_path.write_bytes(plistlib.dumps(plist_data))

            bootstrap = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                capture_output=True,
                text=True,
            )
            assert bootstrap.returncode == 0, f"launchctl bootstrap failed: {bootstrap.stderr}"

            conn, _ = ready_sock.accept()
            with conn:
                conn.settimeout(5)
                chunks = []
                while chunk := conn.recv(64):
                    chunks.append(chunk)
            legacy_pid = int(b"".join(chunks).decode().strip())

        (state / "dashboard.pid").write_text(f"{legacy_pid} {port}\n", encoding="utf-8")

        status = run("--status")
        assert status.returncode == 0, status.stderr
        assert f"http://127.0.0.1:{port}" in status.stdout
        assert f"PID {legacy_pid}" in status.stdout

        restarted = run("--restart", "--no-browser")
        assert restarted.returncode == 0, restarted.stderr
        assert f"http://127.0.0.1:{port}" in restarted.stdout
        new_pid = int((state / "dashboard.pid").read_text(encoding="utf-8").split()[0])
        assert new_pid != legacy_pid
        assert f"PID {new_pid}" in restarted.stdout
        assert not launchd_job_exists(label)
        assert subprocess.run(["ps", "-p", str(legacy_pid)], capture_output=True).returncode != 0
        assert subprocess.run(["ps", "-p", str(new_pid)], capture_output=True).returncode == 0
    finally:
        run("--stop")
        for dom in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            subprocess.run(["launchctl", "bootout", f"{dom}/{label}"], capture_output=True)
        assert not launchd_job_exists(label)


@pytest.mark.parametrize("env_var", ["PYTHONHOME", "PYTHONPATH"])
def test_launcher_ignores_inherited_python_env(launcher, tmp_path, env_var):
    run, project, state = launcher
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    if env_var == "PYTHONHOME":
        bad_value = str(tmp_path / "bad-pythonhome")
    else:
        poison_dir = tmp_path / "poison-pythonpath"
        poison_pip = poison_dir / "pip"
        poison_pip.mkdir(parents=True)
        (poison_pip / "__init__.py").write_text(
            'raise RuntimeError("poison pip loaded from PYTHONPATH")\n',
            encoding="utf-8",
        )
        bad_value = str(poison_dir)

    started = run("--port", str(port), "--no-browser", **{env_var: bad_value})
    log_text = (state / "dashboard.log").read_text(encoding="utf-8") if (state / "dashboard.log").exists() else ""
    assert started.returncode == 0, f"{started.stderr}\n{log_text}"
    assert (project / "pip.log").read_text(encoding="utf-8").splitlines() == ["test-package==1"]
    assert len((project / "servers.log").read_text(encoding="utf-8").splitlines()) == 1

    status = run("--status")
    assert status.returncode == 0, status.stderr
    assert f"http://127.0.0.1:{port}" in status.stdout
