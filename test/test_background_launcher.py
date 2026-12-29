"""Exercise the macOS launcher using isolated binaries and private state."""

from __future__ import annotations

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
import threading
import time
from textwrap import dedent
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    any(shutil.which(command) is None for command in ("bash", "curl", "lsof", "lsappinfo", "shlock", "cc")),
    reason="launcher requires macOS tools and a C compiler",
)

SERVER = r"""
#include <netinet/in.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>
int main(int argc, char **argv) {
    int s = socket(AF_INET, SOCK_STREAM, 0), yes = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in a = {0};
    a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    a.sin_port = htons((unsigned short)atoi(argv[2]));
    if (argc != 4 || bind(s, (void *)&a, sizeof(a)) || listen(s, 8)) return 1;
    for (;;) {
        int c = accept(s, 0, 0); char b[2048];
        if (c < 0) return 2;
        read(c, b, sizeof(b));
        const char *r = "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}";
        write(c, r, 40); close(c);
    }
}
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def launcher(tmp_path):
    project = tmp_path / "test checkout"
    project.mkdir()
    for name in ("launch.sh", "launch_background.sh"):
        shutil.copy2(ROOT / name, project)
    scripts = project / "scripts"
    scripts.mkdir()
    builder = scripts / "build_native.sh"
    builder.write_text(
        '#!/bin/bash\nset -e\nprintf "build\\n" >> "$AI_USAGE_TEST_OUT/builds"\n'
        'if [[ ${AI_USAGE_TEST_BUILD_FAIL:-0} == 1 ]]; then exit 1; fi\n'
        'mkdir -p "$AI_USAGE_TEST_OUT/target/release"\n'
        'cp "$AI_USAGE_TEST_OUT/native-server" "$AI_USAGE_TEST_OUT/target/release/ai-usage-dashboard"\n'
    )
    builder.chmod(0o755)
    source = tmp_path / "server.c"
    source.write_text(SERVER)
    subprocess.run(["cc", str(source), "-o", str(project / "native-server")], check=True)
    state = tmp_path / "state"
    env = {
        **os.environ,
        "AI_USAGE_DASHBOARD_STATE_DIR": str(state),
        "AI_USAGE_LAUNCHD_LABEL": f"com.zerodoxxx.ai-usage-dashboard.test.{os.getpid()}.{tmp_path.name}",
        "AI_USAGE_TEST_OUT": str(project),
        "DASHBOARD_NICE": "0",
    }
    env.pop("AI_USAGE_PREWARM", None)

    def run(*args, **overrides):
        return subprocess.run(
            ["bash", str(project / "launch_background.sh"), *args], cwd=project,
            env={**env, **overrides}, capture_output=True, text=True, timeout=25,
        )

    run.env = env
    yield run, project, state
    run("--stop")


def test_build_launch_reuse_restart_and_stop(launcher):
    run, project, state = launcher
    port = free_port()
    started = run("--no-browser", "--port", str(port))
    assert started.returncode == 0, started.stdout + started.stderr
    pid = int((state / "dashboard.pid").read_text().split()[0])
    assert (project / "builds").read_text().splitlines() == ["build"]
    assert (state / "app/bin/ai-usage-dashboard").is_file()
    assert not (state / "app/run.py").exists()
    assert f"PID {pid}" in run("--status").stdout
    assert f"PID {pid}" in run("--no-browser").stdout
    assert (project / "builds").read_text().splitlines() == ["build"]
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        conflict = run("--restart", "--port", str(occupied.getsockname()[1]), "--no-browser")
    assert conflict.returncode != 0 and "already in use" in conflict.stderr
    assert f"PID {pid}" in run("--status").stdout
    restart = run("--restart", "--setup", "--no-browser")
    assert restart.returncode == 0, restart.stdout + restart.stderr
    new_pid = int((state / "dashboard.pid").read_text().split()[0])
    assert new_pid != pid and (project / "builds").read_text().splitlines() == ["build", "build"]
    assert run("--stop").returncode == 0
    assert not (state / "dashboard.pid").exists()


def test_stop_does_not_signal_unrelated_process(launcher):
    run, _project, state = launcher
    state.mkdir()
    with subprocess.Popen(["sleep", "30"]) as sleeper:
        try:
            (state / "dashboard.pid").write_text(f"{sleeper.pid} 8765\n")
            assert run("--stop").returncode == 0
            assert sleeper.poll() is None
            assert not (state / "dashboard.pid").exists()
        finally:
            sleeper.terminate()


@pytest.fixture
def legacy_python(launcher):
    run, project, state = launcher
    app = state / "app"
    app.mkdir(parents=True)
    conda = project / "conda/envs/ai-usage-dashboard/bin"
    conda.mkdir(parents=True)
    python = conda / "python"
    framework = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    python.symlink_to(framework if framework.is_file() else Path(sys.executable).resolve())
    (app / "run.py").write_text(
        'import os,socket,sys\nfrom http.server import HTTPServer, BaseHTTPRequestHandler\n'
        'class Handler(BaseHTTPRequestHandler):\n'
        ' def do_GET(self): self.send_response(200); self.end_headers()\n'
        's=HTTPServer(("127.0.0.1",int(sys.argv[2])),Handler)\n'
        'c=socket.create_connection(("127.0.0.1",int(os.environ["READY_PORT"])))\n'
        'c.sendall(b"ready"); c.close(); s.serve_forever()\n'
    )
    port = free_port()
    with socket.socket() as ready:
        ready.bind(("127.0.0.1", 0))
        ready.listen(1)
        ready.settimeout(10)
        proc = subprocess.Popen(
            [str(python), "run.py", "--port", str(port), "--no-reload"], cwd=app,
            env={**os.environ, "READY_PORT": str(ready.getsockname()[1])},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        reaper = threading.Thread(target=proc.wait, daemon=True)
        reaper.start()
        try:
            conn, _ = ready.accept()
            with conn:
                assert conn.recv(16) == b"ready"
            marker = state / "dashboard.pid"
            marker.write_text(f"{proc.pid} {port}\n")
            yield run, project, proc, reaper, marker, port
        finally:
            if proc.poll() is None:
                proc.terminate()
            reaper.join(timeout=5)


def test_legacy_python_instance_is_recognized_and_restarted(legacy_python):
    run, project, proc, reaper, marker, port = legacy_python
    marker.write_text(str(proc.pid))
    status = run("--status", AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert status.returncode == 0 and f"PID {proc.pid}" in status.stdout, status.stderr
    reuse = run("--no-browser", AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert reuse.returncode != 0 and "--restart" in reuse.stderr
    failed = run("--restart", "--no-browser", AI_USAGE_CONDA_BASE=str(project / "conda"),
                 AI_USAGE_TEST_BUILD_FAIL="1")
    assert failed.returncode != 0 and proc.poll() is None
    assert f"PID {proc.pid}" in run("--status", AI_USAGE_CONDA_BASE=str(project / "conda")).stdout
    restarted = run("--restart", "--no-browser", AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    assert int(marker.read_text().split()[0]) != proc.pid
    reaper.join(timeout=5)
    assert proc.poll() is not None


def test_setup_handoff_detects_and_restarts_legacy_python(legacy_python):
    run, project, proc, reaper, marker, port = legacy_python
    marker.write_text(str(proc.pid))
    setup_status = run("__setup-status", AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert setup_status.returncode == 0 and setup_status.stdout == f"{proc.pid}\n", setup_status.stderr
    wrong_pid = run("__setup-restart", str(proc.pid + 1), AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert wrong_pid.returncode != 0 and marker.read_text() == str(proc.pid) and proc.poll() is None
    assert not (project / "builds").exists()
    builder = project / "scripts/build_native.sh"
    original_builder = builder.read_text()
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as other:
        try:
            builder.write_text(original_builder + 'printf "%s 8765\\n" "$AI_USAGE_TEST_OTHER_PID" > "$AI_USAGE_DASHBOARD_STATE_DIR/dashboard.pid"\n')
            changed = run("__setup-restart", str(proc.pid), AI_USAGE_CONDA_BASE=str(project / "conda"),
                          AI_USAGE_TEST_OTHER_PID=str(other.pid))
            assert changed.returncode != 0 and proc.poll() is None and other.poll() is None
            assert marker.read_text() == f"{other.pid} 8765\n"
        finally:
            other.terminate()
            builder.write_text(original_builder)
    marker.write_text(str(proc.pid))
    restarted = run("__setup-restart", str(proc.pid), AI_USAGE_CONDA_BASE=str(project / "conda"))
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    new_pid, new_port = marker.read_text().split()
    assert int(new_pid) != proc.pid and int(new_port) == port
    native_status = run("__setup-status")
    assert native_status.returncode == 0 and native_status.stdout == ""
    assert run("__setup-restart", new_pid).returncode != 0
    assert marker.read_text().split() == [new_pid, new_port]
    assert f"PID {new_pid}" in run("--status").stdout
    reaper.join(timeout=5)
    assert proc.poll() is not None


def test_dashboard_survives_terminal_closure(launcher):
    run, project, state = launcher
    port = free_port()
    master, slave = pty.openpty()
    command = f'"{project / "launch_background.sh"}" --port {port} --no-browser; printf "launcher-exit=%s\\n" "$?"'
    terminal = subprocess.Popen(["bash", "-c", command], cwd=project, env=run.env,
                                stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        output = b""
        deadline = time.monotonic() + 20
        while not re.search(rb"launcher-exit=\d+\r?\n", output):
            left = deadline - time.monotonic()
            assert left > 0 and select.select([master], [], [], left)[0], output
            output += os.read(master, 4096)
        assert re.search(rb"launcher-exit=0\r?\n", output), output
        pid = int((state / "dashboard.pid").read_text().split()[0])
        info = subprocess.run(["lsappinfo", "info", f"#{pid}"], capture_output=True, text=True, check=True).stdout
        assert 'bundleID="com.zerodoxxx.ai-usage-dashboard.runner"' in info
        assert 'type="BackgroundOnly"' in info
        assert os.getsid(pid) != terminal.pid
        if terminal.poll() is None:
            os.killpg(terminal.pid, signal.SIGTERM)
        assert f"PID {pid}" in run("--status").stdout
    finally:
        if terminal.poll() is None:
            terminal.terminate()
        terminal.wait(timeout=5)
        os.close(master)


def test_initial_health_failures_retry(launcher):
    run, project, _ = launcher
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
    """))
    started = run("--port", str(free_port()), "--no-browser",
                  BASH_ENV=str(bash_env), AI_USAGE_TEST_READINESS_LOG=str(trace))
    assert started.returncode == 0, started.stdout + started.stderr
    events = trace.read_text().splitlines()
    assert events.count("health") == 3 and "real health" in events
    waits = [float(item.split()[1]) for item in events if item.startswith("wait ")]
    assert len(waits) == 3 and max(waits) <= .25


def test_restart_build_failure_keeps_native_server_running(launcher):
    run, _, state = launcher
    started = run("--port", str(free_port()), "--no-browser")
    assert started.returncode == 0, started.stdout + started.stderr
    pid = int((state / "dashboard.pid").read_text().split()[0])
    failed = run("--restart", "--setup", "--no-browser", AI_USAGE_TEST_BUILD_FAIL="1")
    assert failed.returncode != 0
    assert f"PID {pid}" in run("--status").stdout


def test_interrupted_startup_can_be_stopped(launcher):
    run, project, state = launcher
    # The staged startup process pauses before exec, as a slow launcher could.
    original = (project / "launch.sh").read_text()
    (project / "launch.sh").write_text(
        original.replace('set -euo pipefail', 'set -euo pipefail\nprintf "%s" "$$" > "$AI_USAGE_TEST_OUT/start-pid"\nsleep 30', 1)
    )
    port = free_port()
    env = run.env
    controller = subprocess.Popen(["bash", str(project / "launch_background.sh"), "--port", str(port), "--no-browser"],
                                  cwd=project, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        marker = project / "start-pid"
        while not marker.exists() and controller.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert marker.exists()
        child_pid = int(marker.read_text())
    finally:
        if controller.poll() is None:
            controller.terminate()
        controller.wait(timeout=5)
    stopped = run("--stop")
    assert stopped.returncode == 0, stopped.stderr
    assert not (state / "dashboard.pid").exists()
    assert subprocess.run(["ps", "-p", str(child_pid)], capture_output=True).returncode != 0


def test_previous_launchd_process_can_be_replaced(launcher):
    run, project, state = launcher
    app = state / "app"
    app.mkdir(parents=True)
    conda = project / "conda/envs/ai-usage-dashboard/bin"
    conda.mkdir(parents=True)
    python = conda / "python"
    framework = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    python.symlink_to(framework if framework.is_file() else Path(sys.executable).resolve())
    (app / "run.py").write_text(
        'import os,socket,sys\nfrom http.server import HTTPServer, BaseHTTPRequestHandler\n'
        'class Handler(BaseHTTPRequestHandler):\n'
        ' def do_GET(self): self.send_response(200); self.end_headers()\n'
        's=HTTPServer(("127.0.0.1",int(sys.argv[2])),Handler)\n'
        'c=socket.create_connection(("127.0.0.1",int(os.environ["READY_PORT"])))\n'
        'c.sendall(str(os.getpid()).encode()); c.close(); s.serve_forever()\n'
    )
    port = free_port()
    uid = os.getuid()
    domain = next((d for d in (f"gui/{uid}", f"user/{uid}")
                   if subprocess.run(["launchctl", "print", d], capture_output=True).returncode == 0), None)
    assert domain
    label = run.env["AI_USAGE_LAUNCHD_LABEL"]
    plist = state / "dashboard.plist"
    try:
        with socket.socket() as ready:
            ready.bind(("127.0.0.1", 0)); ready.listen(1); ready.settimeout(10)
            plist.write_bytes(plistlib.dumps({
                "Label": label, "ProgramArguments": [str(python), "run.py", "--port", str(port), "--no-reload"],
                "WorkingDirectory": str(app), "RunAtLoad": True, "KeepAlive": False,
                "StandardOutPath": str(state / "dashboard.log"),
                "StandardErrorPath": str(state / "dashboard.log"),
                "EnvironmentVariables": {"READY_PORT": str(ready.getsockname()[1])},
            }))
            result = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            conn, _ = ready.accept()
            with conn:
                legacy_pid = int(conn.recv(64))
        (state / "dashboard.pid").write_text(f"{legacy_pid} {port}\n")
        status = run("--status", AI_USAGE_CONDA_BASE=str(project / "conda"))
        assert status.returncode == 0 and f"PID {legacy_pid}" in status.stdout, status.stderr
        restarted = run("--restart", "--no-browser", AI_USAGE_CONDA_BASE=str(project / "conda"))
        assert restarted.returncode == 0, restarted.stdout + restarted.stderr
        assert int((state / "dashboard.pid").read_text().split()[0]) != legacy_pid
        assert subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True).returncode != 0
    finally:
        run("--stop")
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)


def test_status_and_stop_do_not_build(launcher):
    run, project, _ = launcher
    assert run("--status").returncode != 0
    assert run("--stop").returncode == 0
    assert not (project / "builds").exists()
    assert not (project / "target").exists()


def test_setup_handoff_rejects_unrecognized_and_stale_processes(launcher):
    run, project, state = launcher
    state.mkdir()
    marker = state / "dashboard.pid"
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as sleeper:
        try:
            marker.write_text(f"{sleeper.pid} 8765\n")
            status = run("__setup-status")
            assert status.returncode == 0 and status.stdout == "" and status.stderr
            assert marker.exists() and sleeper.poll() is None
            restarted = run("__setup-restart", str(sleeper.pid))
            assert restarted.returncode != 0 and marker.exists() and sleeper.poll() is None
            assert not (project / "builds").exists()
        finally:
            sleeper.terminate()
    marker.unlink()
    status = run("__setup-status")
    assert status.returncode == 0 and status.stdout == ""
    assert run("__setup-restart", "99999999").returncode != 0
    assert not marker.exists() and not (project / "builds").exists()
    for args in (("__setup-status", "--restart"), ("--no-browser", "__setup-status"),
                 ("__setup-restart", "123", "--port", "8765")):
        assert run(*args).returncode != 0


@pytest.mark.parametrize("db_path", ["relative/db.sqlite", "~/db.sqlite", "~"])
def test_background_forwards_codex_home_and_checkout_relative_database(launcher, db_path):
    run, project, state = launcher
    launch = project / "launch.sh"
    launch.write_text(launch.read_text().replace(
        'set -euo pipefail',
        'set -euo pipefail\nprintf "%s\\n%s\\n" "$CODEX_HOME" "$AI_USAGE_DB_PATH" > "$AI_USAGE_TEST_OUT/forwarded-env"',
        1,
    ))
    result = run("--port", str(free_port()), "--no-browser",
                 CODEX_HOME=str(project / "codex home"), AI_USAGE_DB_PATH=db_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (project / "forwarded-env").read_text().splitlines() == [
        str(project / "codex home"), db_path if db_path.startswith("~") else str(project / db_path)
    ]
    assert (state / "dashboard.pid").exists()


def test_setup_offers_the_managed_python_server_a_native_restart(legacy_python, tmp_path):
    run, project, proc, reaper, marker, port = legacy_python
    home = tmp_path / "disposable home"
    home.mkdir()
    shutil.copy2(ROOT / "setup.sh", project / "setup.sh")
    shutil.copy2(ROOT / "target/release/ai-usage-dashboard", project / "native-server")
    env = {
        "HOME": str(home), "PATH": os.environ["PATH"],
        "AI_USAGE_DASHBOARD_STATE_DIR": str(marker.parent),
        "AI_USAGE_LAUNCHD_LABEL": run.env["AI_USAGE_LAUNCHD_LABEL"],
        "AI_USAGE_TEST_OUT": str(project), "AI_USAGE_CONDA_BASE": str(project / "conda"),
        "AI_USAGE_DB_PATH": "custom store/usage.db", "AI_USAGE_PREWARM": "0",
        "AI_USAGE_T3_SYNC": "0", "AI_USAGE_OFFLINE": "1",
    }
    for answer in ("n", "y"):
        result = subprocess.run(
            [str(project / "setup.sh")], cwd=tmp_path, env=env, input=f"n\nnone\n{answer}\n",
            text=True, capture_output=True, timeout=25,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "managed Python dashboard" in result.stdout
        assert "Run ./launch.sh" not in result.stdout
        if answer == "n":
            assert proc.poll() is None and marker.read_text().split()[0] == str(proc.pid)
            assert not (project / "custom store/usage.db").exists()
        else:
            assert "Rust dashboard is running" in result.stdout
    reaper.join(timeout=5)
    assert proc.poll() is not None and marker.read_text().split()[1] == str(port)
    assert (project / "custom store/usage.db").is_file()
    assert not (marker.parent / "app/custom store/usage.db").exists()
    assert (marker.parent / "app/bin/ai-usage-dashboard").read_bytes() == (project / "native-server").read_bytes()
    assert run("__setup-status").stdout == ""
    assert f"127.0.0.1:{port}" in run("--status").stdout
