"""Exercise setup with the built Rust executable and a disposable home."""

from contextlib import closing
import json
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / 'target/release/ai-usage-dashboard'
SHARED = '.local/share/ai-usage/usage.db'
OLD = '.gemini/antigravity-cli/token_usage.db'
CONFIGS = {
    'codex': '.codex/hooks.json',
    'claude': '.claude/settings.json',
    'agy': '.gemini/config/hooks.json',
}


@pytest.fixture
def setup(tmp_path):
    repo = tmp_path / 'dashboard checkout'
    home = tmp_path / "owner's home"
    home.mkdir()
    (repo / 'scripts').mkdir(parents=True)
    for name in ('setup.sh', 'launch.sh', 'launch_background.sh', 'scripts/build_native.sh'):
        shutil.copy2(ROOT / name, repo / name)
    # Use the same release executable as the rest of the integration suite.
    # Stand in for Cargo so the test doesn't rebuild all crates per temporary home.
    tools = tmp_path / 'tools'
    tools.mkdir()
    cargo = tools / 'cargo'
    cargo.write_text('''#!/bin/bash
set -eu
[[ "$*" == "build --locked --release --bin ai-usage-dashboard" ]]
mkdir -p "$CARGO_TARGET_DIR/release"
cp "$TEST_BINARY" "$CARGO_TARGET_DIR/release/ai-usage-dashboard"
''')
    cargo.chmod(0o755)
    for name in ('python', 'python3', 'pip', 'pip3', 'conda'):
        command = tools / name
        command.write_text('#!/bin/sh\necho "$0" >> "$HOME/unexpected-python"\nexit 93\n')
        command.chmod(0o755)
    env = {
        'HOME': str(home), 'PATH': f'{tools}:/usr/bin:/bin:/usr/sbin:/sbin',
        'TEST_BINARY': str(BINARY), 'AI_USAGE_OFFLINE': '1', 'AI_USAGE_T3_SYNC': '0',
        'AI_USAGE_PREWARM': '0',
    }

    def run(*answers, **extra):
        result = subprocess.run(
            [str(repo / 'setup.sh')], cwd=tmp_path, env={**env, **extra},
            input=''.join(f'{answer}\n' for answer in answers),
            text=True, capture_output=True, timeout=30,
        )
        assert not (home / 'unexpected-python').exists()
        return result

    return run, home, repo


def seed(path, version=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript((ROOT / 'native/writer/schema.sql').read_text())
        db.execute(f'PRAGMA user_version={version}')
        db.execute("""INSERT INTO sessions(session_id,timestamp,date,model,total_tokens,updated_at)
                      VALUES('keep','2026-10-03','2026-10-03','test',123,'2026-10-03')""")
        db.execute("""INSERT INTO token_events(session_id,step_index,timestamp,model,total_tokens)
                      VALUES('keep',0,'2026-10-03','test',123)""")
        db.execute("INSERT INTO usage_capture_state VALUES('codex',1,'then','then')")


def old_hook(home, provider, db):
    config = home / CONFIGS[provider]
    config.parent.mkdir(parents=True, exist_ok=True)
    publisher = (config.parents[1] if provider == 'agy' else config.parent) / 'usage-publisher'
    publisher.mkdir()
    if provider == 'codex':
        script = publisher / 'launch.py'
        shutil.copy2(ROOT / 'test/fixtures/legacy_codex_launcher.txt', script)
    else:
        script = publisher / 'releases' / ('a' * 64) / 'scripts' / f'{provider}_usage_writer.py'
    command = shlex.join(['PYTHONDONTWRITEBYTECODE=1', '/old/.venv/bin/python',
                           str(script), '--db', str(db)])
    if provider == 'agy':
        command += ' --gemini-home ' + shlex.quote(str(publisher.parent))
        handler = {'type': 'command', 'command': command}
        data = {'agy-token-tracker': {'enabled': True, 'Stop': [handler], 'PostInvocation': [handler]},
                'unrelated': {'enabled': False, 'Stop': [{'type': 'command', 'command': 'echo keep'}]}}
    else:
        events = ['Stop', 'SubagentStop', 'SessionEnd']
        if provider == 'codex':
            events.append('Interrupt')
        data = {'hooks': {}, 'unrelated': 'keep'}
        for event in events:
            short = event in ('Interrupt', 'SessionEnd')
            deadline = ' --deadline-seconds ' + ('2.5' if short else '25')
            data['hooks'][event] = [{'hooks': [{
                'type': 'command', 'command': command + (deadline if provider == 'codex' else ''),
                'timeout': 3 if short and provider == 'codex' else 30, 'async': provider == 'claude',
            }]}]
    config.write_text(json.dumps(data))
    return config


def installed_command(config, provider):
    data = json.loads(config.read_text())
    if provider == 'agy':
        return data['agy-token-tracker']['Stop'][0]['command']
    return data['hooks']['Stop'][0]['hooks'][0]['command']


def test_fresh_setup_selects_only_requested_hooks_and_imports(setup):
    run, home, repo = setup
    transcript = home / '.gemini/antigravity-cli/brain/example/transcript.jsonl'
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({
        'type': 'PLANNER_RESPONSE', 'created_at': '2026-10-01T00:00:00Z',
        'input_tokens': 10, 'cache_read_tokens': 2, 'output_tokens': 3,
    }) + '\n')
    result = run('n', '1,unknown', '3, 1,3', 'y', 'n', 'y')
    assert result.returncode == 0, result.stderr
    assert 'unknown' in result.stdout.lower()
    assert 'Claude Code history?' not in result.stdout
    assert not (repo / '.venv').exists()
    assert not (home / '.claude').exists()
    for provider in ('codex', 'agy'):
        command = shlex.split(installed_command(home / CONFIGS[provider], provider))
        assert command[1:4] == [f'{provider}-hook', '--db', str(home / SHARED)]
        assert Path(command[0]).read_bytes() == BINARY.read_bytes()
    with closing(sqlite3.connect(home / SHARED)) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (1,)
        assert db.execute('SELECT provider,total_tokens FROM sessions').fetchall() == [('antigravity', 15)]
        assert db.execute('SELECT * FROM usage_capture_state').fetchall() == []


def test_history_can_be_selected_without_installing_hooks(setup):
    run, home, _ = setup
    transcript = home / '.claude/projects/project/session.jsonl'
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({
        'type': 'assistant', 'sessionId': 'unit', 'timestamp': '2026-10-01T00:00:00Z',
        'message': {'id': 'response', 'model': 'claude-sonnet-4-5',
                    'usage': {'input_tokens': 100, 'output_tokens': 20}},
    }) + '\n')
    result = run('n', 'Claude Code', 'n', 'y')
    assert result.returncode == 0, result.stderr
    assert not (home / '.claude/settings.json').exists()
    assert not (home / '.codex').exists() and not (home / '.gemini').exists()
    assert (home / SHARED).is_file()
    with closing(sqlite3.connect(home / SHARED)) as db:
        assert db.execute('SELECT provider,total_tokens FROM sessions').fetchall() == [('claude-code', 120)]


def test_upgrade_replaces_only_selected_python_hooks_and_keeps_shared_history(setup):
    run, home, repo = setup
    db_path = home / SHARED
    seed(db_path)
    key = home / '.config/ai-usage-dashboard/artificial-analysis.key'
    key.parent.mkdir(parents=True)
    key.write_text('existing-key')
    marker = repo / '.venv/.ai-usage-dashboard-requirements'
    marker.parent.mkdir()
    marker.write_text('existing-environment')
    configs = {name: old_hook(home, name, db_path) for name in CONFIGS}
    original = {name: path.read_bytes() for name, path in configs.items()}
    for _ in range(2):
        result = run('n', 'Codex, GEMINI', 'y', 'n', 'n')
        assert result.returncode == 0, result.stderr
        assert 'existing-key' not in result.stdout + result.stderr
        assert configs['claude'].read_bytes() == original['claude']
        for provider in ('codex', 'agy'):
            config = configs[provider]
            assert shlex.split(installed_command(config, provider))[1] == f'{provider}-hook'
            assert '/old/.venv' not in config.read_text()
            assert 'unrelated' in json.loads(config.read_text())
            assert [f.read_bytes() for f in config.parent.glob(config.name + '.*.bak')] == [original[provider]]
        assert (home / '.codex/usage-publisher/launch.py').read_bytes() == BINARY.read_bytes()
        assert key.read_text() == 'existing-key' and marker.read_text() == 'existing-environment'
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute('SELECT session_id,total_tokens FROM sessions').fetchall() == [('keep', 123)]
            assert db.execute('SELECT session_id,total_tokens FROM token_events').fetchall() == [('keep', 123)]
            assert db.execute('SELECT * FROM usage_capture_state').fetchall() == [('codex', 1, 'then', 'then')]


def test_preflight_fails_before_changing_other_providers_or_the_database(setup):
    run, home, _ = setup
    config = home / CONFIGS['claude']
    config.parent.mkdir()
    config.write_text('invalid settings')
    result = run('n', 'all', 'y', 'n', 'n', 'n')
    assert result.returncode != 0
    assert 'settings.json' in result.stderr and 'Setup complete' not in result.stdout
    assert not (home / '.codex').exists() and not (home / '.gemini').exists()
    assert not (home / SHARED).exists() and config.read_text() == 'invalid settings'


def test_database_error_blocks_hook_changes(setup):
    run, home, _ = setup
    seed(home / SHARED, version=9)
    result = run('n', 'all', 'y', 'n', 'n', 'n')
    assert result.returncode != 0
    assert '9' in result.stderr and 'Setup complete' not in result.stdout
    assert not any((home / file).exists() for file in CONFIGS.values())


@pytest.mark.parametrize('provider', CONFIGS)
def test_preserves_a_custom_python_database_pin_until_user_chooses(setup, provider):
    run, home, _ = setup
    custom = home / 'private store/usage.db'
    seed(custom)
    config = old_hook(home, provider, custom)
    before = config.read_bytes()
    result = run('n', provider, 'y', 'n', 'n')
    assert 'AI_USAGE_DB_PATH' in result.stdout + result.stderr
    assert not (home / SHARED).exists() and config.read_bytes() == before
    result = run('n', provider, 'y', 'n', AI_USAGE_DB_PATH=str(custom))
    assert result.returncode == 0, result.stderr
    assert shlex.split(installed_command(config, provider))[1:4] == [f'{provider}-hook', '--db', str(custom)]
    assert not (home / SHARED).exists()


def test_old_database_copy_is_optional_and_never_replaces_existing_history(setup):
    run, home, _ = setup
    old = home / OLD
    seed(old, version=0)
    result = run('n', 'none', 'n')
    assert result.returncode == 0 and not (home / SHARED).exists()
    result = run('n', 'none', 'y')
    assert result.returncode == 0, result.stderr
    assert 'Copied and verified' in result.stdout
    target = home / SHARED
    assert target.is_file()
    with closing(sqlite3.connect(old)) as source, closing(sqlite3.connect(target)) as shared:
        assert source.execute('PRAGMA user_version').fetchone() == (0,)
        assert shared.execute('PRAGMA user_version').fetchone() == (1,)
        assert shared.execute('SELECT total_tokens FROM sessions').fetchall() == [(123,)]
        shared.execute("UPDATE sessions SET total_tokens=456")
        shared.commit()
    result = run('n', 'claude', 'y', 'n', 'y')
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(target)) as shared:
        assert shared.execute('SELECT total_tokens FROM sessions').fetchall() == [(456,)]


@pytest.mark.parametrize('provider', ['claude', 'agy'])
def test_old_installer_with_missing_custom_interpreter_keeps_its_history(setup, provider):
    run, home, _ = setup
    old = home / 'previous store/usage.db'
    new = home / 'chosen store/usage.db'
    seed(old)
    config = old_hook(home, provider, old)
    config.write_text(config.read_text().replace('/old/.venv/bin/python', '/old/custom-wrapper'))
    result = run('n', provider, 'y', 'n', 'y', AI_USAGE_DB_PATH=str(new))
    assert result.returncode == 0, result.stderr
    assert 'custom-wrapper' not in config.read_text()
    assert shlex.split(installed_command(config, provider))[1:4] == [f'{provider}-hook', '--db', str(new)]
    assert new.is_file() and old.is_file()
    for path in (new, old):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('SELECT total_tokens FROM sessions').fetchall() == [(123,)]


def test_inconsistent_pins_cannot_silently_redirect_history(setup):
    run, home, _ = setup
    paths = [old_hook(home, name, home / f'{name}.db') for name in ('claude', 'codex')]
    before = [config.read_bytes() for config in paths]
    result = run('n', '1 2', 'y', 'y', 'y')
    assert result.returncode != 0 and 'AI_USAGE_DB_PATH' in result.stderr
    assert [config.read_bytes() for config in paths] == before
    assert not (home / SHARED).exists()


def test_setup_reports_antigravity_backfill_database_failure(setup):
    run, home, _ = setup
    db_path = home / SHARED
    seed(db_path)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TRIGGER refuse BEFORE INSERT ON sessions WHEN NEW.session_id='example'
                     BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    history = home / '.gemini/antigravity-cli/brain/example/transcript.jsonl'
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': '2026-10-01T00:00:00Z',
                                   'input_tokens': 10, 'cache_read_tokens': 2, 'output_tokens': 3}))
    other = history.parents[1] / 'later/transcript.jsonl'
    other.parent.mkdir()
    shutil.copy2(history, other)
    result = run('n', 'agy', 'n', 'y')
    assert result.returncode != 0
    assert 'Setup complete' not in result.stdout
    assert 'Antigravity' in result.stderr and 'write failed' in result.stderr
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute('SELECT session_id FROM sessions ORDER BY 1').fetchall() == [('keep',), ('later',)]


def test_pre_capture_python_install_recognizes_the_same_db_through_a_home_symlink(setup):
    run, home, _ = setup
    alias = home.parent / 'home alias'
    alias.symlink_to(home, target_is_directory=True)
    # The Python installer resolved the home before pinning --db, even when
    # the database and its parent directory had not yet been created.
    config = old_hook(home.resolve(), 'codex', home.resolve() / SHARED)
    result = run('n', 'codex', 'y', 'n', HOME=str(alias))
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'different database' not in result.stdout
    assert (home / SHARED).is_file()
    command = shlex.split(installed_command(config, 'codex'))
    assert command[1] == 'codex-hook' and Path(command[3]).samefile(home / SHARED)


def test_symlink_to_gemini_home_does_not_hide_an_old_database_pin(setup):
    run, home, _ = setup
    old = home / 'custom.db'
    seed(old)
    config = old_hook(home, 'agy', old)
    original = config.read_text().replace('/old/.venv/bin/python', '/old/custom-wrapper')
    config.write_text(original)
    script = Path(shlex.split(installed_command(config, 'agy'))[2])
    script.parent.mkdir(parents=True)
    alias = home / 'gemini alias'
    alias.symlink_to(home / '.gemini', target_is_directory=True)
    result = run('n', 'agy', 'y', 'n', 'n', 'n', GEMINI_HOME=str(alias))
    assert 'AI_USAGE_DB_PATH' in result.stdout + result.stderr
    assert config.read_text() == original and not (home / SHARED).exists()
