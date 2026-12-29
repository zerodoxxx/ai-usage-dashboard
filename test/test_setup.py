import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def project(tmp_path):
    repo = tmp_path / 'dashboard checkout'
    (repo / 'scripts').mkdir(parents=True)
    shutil.copy(ROOT / 'setup.sh', repo / 'setup.sh')
    builder = repo / 'scripts' / 'build_native.sh'
    builder.write_text('''#!/bin/bash
set -e
printf '%s\\n' build >> "$TEST_COMMAND_LOG"
mkdir -p "$(dirname "$0")/../target/release"
cp "$TEST_STUB" "$(dirname "$0")/../target/release/ai-usage-dashboard"
''')
    builder.chmod(0o755)
    binary = tmp_path / 'binary'
    binary.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$TEST_COMMAND_LOG"\n')
    binary.chmod(0o755)
    log = tmp_path / 'commands.log'
    env = {'PATH': os.environ['PATH'], 'HOME':str(tmp_path), 'TEST_COMMAND_LOG':str(log), 'TEST_STUB':str(binary)}
    return repo, log, env


def run(repo, env, answers):
    return subprocess.run(['bash', str(repo / 'setup.sh')], input=answers, text=True,
                          capture_output=True, env=env, timeout=20)


def test_setup_builds_and_declining_all_options_has_no_side_effects(tmp_path):
    repo, log, env = project(tmp_path)
    result = run(repo, env, 'no\nno\nno\nno\nno\nno\nno\n')
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ['build']
    assert not (repo / '.venv').exists()
    assert not (tmp_path / '.config').exists()
    assert 'simulator' in result.stdout.lower()


def test_setup_runs_only_approved_native_operations(tmp_path):
    repo, log, env = project(tmp_path)
    result = run(repo, env, 'invalid\nYES\nall\ny\ny\ny\ny\n')
    assert result.returncode == 0, result.stderr
    assert 'Please answer yes or no' in result.stdout
    assert log.read_text().splitlines() == [
        'build', 'configure-aa', '__setup-check codex claude agy', '__setup-db',
        'install-hooks codex', 'install-hooks claude',
        'install-hooks agy', 'codex-hook --backfill', 'claude-hook --backfill',
        'agy-hook __setup-backfill',
    ]


def test_setup_stops_when_build_fails(tmp_path):
    repo, log, env = project(tmp_path)
    builder = repo / 'scripts' / 'build_native.sh'
    builder.write_text('#!/bin/bash\nexit 42\n')
    result = run(repo, env, 'yes\n' * 7)
    assert result.returncode == 42
    assert not log.exists()
    assert 'Install Codex' not in result.stdout


def test_configure_aa_uses_hidden_terminal_input_and_private_permissions(tmp_path):
    import errno
    import pty
    import select
    import signal
    import time

    binary = ROOT / 'target/release/ai-usage-dashboard'
    assert binary.is_file(), 'Build the native dashboard before running setup integration tests'
    pid, terminal = pty.fork()
    if pid == 0:
        os.execve(str(binary), [str(binary), 'configure-aa'], {**os.environ, 'HOME':str(tmp_path)})
    output = b''
    sent = False
    closed = False
    exit_status = None
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], max(0, deadline-time.monotonic()))
            if not ready:
                break
            try:
                data = os.read(terminal, 8192)
            except OSError as err:
                if err.errno != errno.EIO:
                    raise
                closed = True
                break
            if not data:
                closed = True
                break
            output += data
            if not sent and b'Artificial Analysis API key:' in output:
                os.write(terminal,b'test-key-123\n')
                sent = True
        if closed:
            _, exit_status = os.waitpid(pid, 0)
    finally:
        if exit_status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(terminal)
    assert sent and os.waitstatus_to_exitcode(exit_status) == 0, output.decode(errors='replace')
    assert b'test-key-123' not in output
    path = tmp_path / '.config/ai-usage-dashboard/artificial-analysis.key'
    assert path.read_text() == 'test-key-123'
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
