"""Read-only doctor checks using installed-looking fixtures, never real HOME."""
from datetime import datetime, timedelta, timezone
import json
import os
import plistlib
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys

import pytest

from scripts import doctor


def ensure_schema(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript((doctor.PROJECT_ROOT / "native/writer/schema.sql").read_text())
        db.execute("PRAGMA user_version=1")
        db.execute("PRAGMA journal_mode=WAL")


class LegacyFixture:
    def __init__(self, name, events):
        self.HOOK_EVENTS = events
        self.PUBLISHER_RELATIVE_PATH = Path(f"scripts/{name}_usage_writer.py")
        self.LAUNCHER_NAME = "launch.py"
        self._LAUNCHER_SOURCE = (Path(__file__).parent / "fixtures/legacy_codex_launcher.txt").read_text()

    def _copy_payload(self, root, stage):
        writer = stage / self.PUBLISHER_RELATIVE_PATH
        writer.parent.mkdir(parents=True)
        writer.write_text("# frozen fixture\n")
        (stage / "src").mkdir()
        (stage / "src/__init__.py").write_text("")

    _artifact_digest = staticmethod(doctor._artifact_digest)

    @staticmethod
    def _hook_command(python, script, db):
        return shlex.join([str(python), str(script), "--db", str(db)])


def _expected_digest(installer):
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as root:
        stage = Path(root)
        installer._copy_payload(doctor.PROJECT_ROOT, stage)
        return installer._artifact_digest(stage)


CODEX = LegacyFixture("codex", doctor.EVENTS["codex"])
CLAUDE = LegacyFixture("claude", doctor.EVENTS["claude"])


@pytest.fixture
def healthy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("AI_USAGE_DB_PATH", raising=False)
    db = home / ".local/share/ai-usage/usage.db"
    ensure_schema(db)
    with sqlite3.connect(db) as connection:
        for provider in ("codex", "claude-code", "antigravity"):
            connection.execute(
                "INSERT INTO sessions (session_id, provider, timestamp, date, model, updated_at) "
                "VALUES (?, ?, 't', 'd', 'm', ?)",
                (provider + ":s", provider, datetime.now(timezone.utc).isoformat()),
            )
            connection.execute(
                "INSERT INTO token_events (session_id, provider, step_index, timestamp, model) "
                "VALUES (?, ?, 0, 't', 'm')", (provider + ":s", provider),
            )
    connection.close()
    # Closing the final SQLite connection checkpoints the WAL.
    for name, installer, filename in (
        ("codex", CODEX, "hooks.json"),
        ("claude", CLAUDE, "settings.json"),
    ):
        stage = tmp_path / (name + "-stage")
        installer._copy_payload(doctor.PROJECT_ROOT, stage)
        digest = CODEX._artifact_digest(stage)
        assert _expected_digest(installer) == digest
        release = home / f".{name}/usage-publisher/releases" / digest
        release.parent.mkdir(parents=True)
        stage.rename(release)
        script = release / installer.PUBLISHER_RELATIVE_PATH
        if name == "codex":
            publisher_dir = home / ".codex/usage-publisher"
            launcher = publisher_dir / installer.LAUNCHER_NAME
            launcher.write_bytes(installer._LAUNCHER_SOURCE.encode("utf-8"))
            (publisher_dir / "current").symlink_to(Path("releases") / digest)
            command = "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
                sys.executable, str(launcher), "--db", str(db), "--deadline-seconds", "25",
            ])
        else:
            command = installer._hook_command(Path(sys.executable), script, db)
        document = {"hooks": {event: [{"hooks": [{"type": "command", "command": command,
                                                   "async": False}]}]
                               for event in installer.HOOK_EVENTS}}
        (home / f".{name}" / filename).write_text(json.dumps(document))
    agy = home / ".gemini/config/hooks.json"
    agy.parent.mkdir(parents=True)
    agy.write_text(json.dumps({"agy-token-tracker": {"enabled": True, "Stop": [
        {"type": "command", "command": f"{sys.executable} {home}/track_usage.py"}
    ]}}))
    plist = home / "Library/LaunchAgents" / f"{doctor.LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/>")
    log = home / ".codex/usage-retention/retention.log"
    log.parent.mkdir(parents=True)
    log.write_text("previous run\nretention completed\n")
    backups = db.parent / "backups"
    backups.mkdir()
    (backups / "backup.db").write_bytes(b"backup")

    def launchctl(command, **kwargs):
        assert command == ["launchctl", "print", f"gui/{os.getuid()}/{doctor.LABEL}"]
        return subprocess.CompletedProcess(command, 0, "loaded", "")

    monkeypatch.setattr(doctor.subprocess, "run", launchctl)
    return home, db


def _rows(report):
    return {row["check"]: row for row in report["checks"]}


def _change_hook(home, provider, event, field, value):
    path = home / (".codex/hooks.json" if provider == "codex" else ".claude/settings.json")
    config = json.loads(path.read_text())
    config["hooks"][event][0]["hooks"][0][field] = value
    path.write_text(json.dumps(config))


def test_doctor_ok_table_json_and_read_only(healthy, capsys):
    home, db = healthy
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
              for path in home.rglob("*") if path.is_file()}
    assert doctor.main(["--home", str(home)]) == 2
    table = capsys.readouterr().out
    assert "CHECK" in table and str(db) in table and "sessions=1 events=1" in table
    assert doctor.main(["--home", str(home), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "WARN"
    assert _rows(report)["retention.log"]["last_line"] == "retention completed"
    after = {path: (path.read_bytes(), path.stat().st_mtime_ns)
             for path in home.rglob("*") if path.is_file()}
    assert before == after


@pytest.mark.parametrize("provider,event", [("codex", "Interrupt"), ("claude", "SessionEnd")])
def test_doctor_missing_hooks(healthy, provider, event):
    home, _ = healthy
    path = home / (".codex/hooks.json" if provider == "codex" else ".claude/settings.json")
    document = json.loads(path.read_text())
    document["hooks"].pop(event)
    path.write_text(json.dumps(document))
    report = doctor.diagnose(home)
    assert report["exit_code"] == 1
    assert _rows(report)[f"{provider}.{event}.present"]["status"] == "FAIL"


def test_doctor_async_hook(healthy):
    home, _ = healthy
    _change_hook(home, "codex", "Stop", "async", True)
    report = doctor.diagnose(home)
    assert report["exit_code"] == 1
    assert _rows(report)["codex.Stop.sync"]["status"] == "FAIL"


def test_doctor_async_claude_hook_is_ok(healthy):
    home, _ = healthy
    _change_hook(home, "claude", "Stop", "async", True)
    report = doctor.diagnose(home)
    assert _rows(report)["claude.Stop.sync"]["status"] == "OK"
    assert report["exit_code"] == 2


def test_doctor_stale_provider(healthy):
    home, db = healthy
    stale = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE sessions SET updated_at=? WHERE provider='codex'", (stale,))
    connection.close()
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    row = _rows(report)["provider.codex"]
    assert row["status"] == "WARN" and "STALE" in row["detail"]
    assert row["last_write"] == stale


@pytest.mark.parametrize("entry", [{"type": "command"}, {"name": "broken"}, {}, "bad"])
def test_doctor_malformed_agy_hooks(healthy, entry):
    home, _ = healthy
    path = home / ".gemini/config/hooks.json"
    config = json.loads(path.read_text())
    config["agy-token-tracker"]["Stop"].append(entry)
    path.write_text(json.dumps(config))
    report = doctor.diagnose(home)
    assert report["exit_code"] == 1
    assert _rows(report)["agy.entries"]["status"] == "FAIL"


def test_doctor_bad_db_pin_and_missing_interpreter(healthy):
    home, db = healthy
    path = home / ".codex/hooks.json"
    config = json.loads(path.read_text())
    handler = config["hooks"]["Stop"][0]["hooks"][0]
    handler["command"] = handler["command"].replace(str(db), str(db.with_name("wrong.db"))).replace(
        sys.executable, str(home / "missing-python")
    )
    path.write_text(json.dumps(config))
    rows = _rows(doctor.diagnose(home))
    assert rows["codex.Stop.db"]["status"] == "FAIL"
    assert rows["codex.Stop.interpreter"]["status"] == "FAIL"


def test_doctor_warns_that_legacy_release_cannot_be_compared(healthy):
    home, _ = healthy
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["codex.Stop.digest"]["status"] == "WARN"


def test_doctor_legacy_codex_command_preserved(healthy):
    home, db = healthy
    digest = _expected_digest(CODEX)
    script = home / ".codex/usage-publisher/releases" / digest / CODEX.PUBLISHER_RELATIVE_PATH
    legacy_cmd = (
        f"PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={digest} "
        + shlex.join([sys.executable, str(script), "--db", str(db), "--deadline-seconds", "25"])
    )
    for event in CODEX.HOOK_EVENTS:
        _change_hook(home, "codex", event, "command", legacy_cmd)
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 2
    assert rows["codex.Stop.release"]["status"] == "OK"
    assert rows["codex.Stop.pinned_digest"]["status"] == "OK"
    assert "codex.Stop.launcher" not in rows
    assert "codex.Stop.current" not in rows

    _change_hook(home, "codex", "Stop", "command", shlex.join([sys.executable, str(script), "--db", str(db)]))
    broken = _rows(doctor.diagnose(home))
    assert broken["codex.Stop.pinned_digest"]["status"] == "FAIL"


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "not_symlink",
        "dangling",
        "outside",
        "releases_root",
        "too_deep",
        "absolute",
        "dot_relative",
        "indirect",
        "non_hex",
    ],
)
def test_doctor_bad_current_pointer(healthy, tmp_path, mode):
    home, _ = healthy
    publisher_dir = home / ".codex/usage-publisher"
    current = publisher_dir / "current"
    target = current.resolve()
    current.unlink()
    if mode == "not_symlink":
        current.mkdir()
    elif mode == "dangling":
        current.symlink_to(Path("releases/does-not-exist"))
    elif mode == "outside":
        outside = tmp_path / "outside"
        outside.mkdir()
        current.symlink_to(outside)
    elif mode == "releases_root":
        current.symlink_to("releases")
    elif mode == "too_deep":
        current.symlink_to(target / "scripts")
    elif mode == "absolute":
        current.symlink_to(target)
    elif mode == "dot_relative":
        current.symlink_to(f"./releases/{target.name}")
    elif mode == "indirect":
        alias_name = "a" * 64 if target.name != "a" * 64 else "b" * 64
        alias = publisher_dir / "releases" / alias_name
        alias.symlink_to(target)
        current.symlink_to(Path("releases") / alias_name)
    elif mode == "non_hex":
        bad_dir = publisher_dir / "releases/not-a-digest"
        target.rename(bad_dir)
        current.symlink_to(Path("releases") / bad_dir.name)
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 1
    assert rows["codex.Stop.current"]["status"] == "FAIL"
    assert rows["codex.Stop.release"]["status"] == "FAIL"
    assert rows["codex.Stop.digest"]["status"] == "FAIL"


def test_doctor_ignores_unrelated_launch_py_hooks_and_accepts_normalized_launcher(healthy, monkeypatch):
    home, db = healthy
    publisher_dir = home / ".codex/usage-publisher"
    path = home / ".codex/hooks.json"
    config = json.loads(path.read_text())
    config["hooks"]["Stop"][0]["hooks"].extend([
        {"type": "command", "command": f"{sys.executable} /other/{CODEX.LAUNCHER_NAME}", "async": True},
        {"type": "command", "command": f"{sys.executable} ~/other/{CODEX.LAUNCHER_NAME}", "async": True},
    ])
    config["hooks"]["Stop"].append(
        {"hooks": [{"type": "command", "command": f"{sys.executable} {CODEX.LAUNCHER_NAME}", "async": True}]},
    )
    path.write_text(json.dumps(config))

    monkeypatch.chdir(publisher_dir)
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 2
    assert rows["codex.Stop.present"]["detail"] == "1 usage hooks"
    assert rows["codex.Stop.launcher"]["status"] == "OK"
    assert not any(key.startswith("codex.Stop.0.") for key in rows)

    normalized = f"~/.codex/usage-publisher/../usage-publisher/{CODEX.LAUNCHER_NAME}"
    _change_hook(home, "codex", "Stop", "command", shlex.join([sys.executable, normalized, "--db", str(db)]))
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 2
    assert rows["codex.Stop.launcher"]["status"] == "OK"


def test_doctor_bad_launcher_and_release_hash(healthy):
    home, db = healthy
    publisher_dir = home / ".codex/usage-publisher"
    launcher = publisher_dir / CODEX.LAUNCHER_NAME

    wrong = home / ".codex/other" / launcher.name
    wrong.parent.mkdir()
    wrong.write_text("import sys\n")
    _change_hook(home, "codex", "Stop", "command", shlex.join([sys.executable, str(wrong), "--db", str(db)]))
    only_wrong = _rows(doctor.diagnose(home))
    assert only_wrong["codex.Stop.present"]["status"] == "FAIL"
    assert "codex.Stop.launcher" not in only_wrong

    _change_hook(home, "codex", "Stop", "command", shlex.join([sys.executable, str(launcher), "--db", str(db)]))
    launcher.write_text("def broken(:\n")
    assert _rows(doctor.diagnose(home))["codex.Stop.launcher"]["status"] == "FAIL"

    launcher.write_text("   \n")
    assert _rows(doctor.diagnose(home))["codex.Stop.launcher"]["status"] == "FAIL"

    launcher.unlink()
    assert _rows(doctor.diagnose(home))["codex.Stop.launcher"]["status"] == "FAIL"

    launcher.symlink_to(wrong)
    assert _rows(doctor.diagnose(home))["codex.Stop.launcher"]["status"] == "FAIL"

    launcher.unlink()
    launcher.write_text("import sys\n")
    assert _rows(doctor.diagnose(home))["codex.Stop.launcher"]["status"] == "FAIL"

    launcher.write_bytes(CODEX._LAUNCHER_SOURCE.encode("utf-8"))
    current = publisher_dir / "current"
    bad_name = "0" * 64 if current.resolve().name != "0" * 64 else "1" * 64
    bad_release = publisher_dir / "releases" / bad_name
    current.resolve().rename(bad_release)
    current.unlink()
    current.symlink_to(Path("releases") / bad_release.name)
    rows = _rows(doctor.diagnose(home))
    assert rows["codex.Stop.current"]["status"] == "OK"
    assert rows["codex.Stop.release"]["status"] == "FAIL"

    real_publisher = home / ".codex/real-usage-publisher"
    publisher_dir.rename(real_publisher)
    publisher_dir.symlink_to(real_publisher)
    symlinked_dir = _rows(doctor.diagnose(home))
    assert symlinked_dir["codex.Stop.launcher"]["status"] == "FAIL"
    assert symlinked_dir["codex.Stop.current"]["status"] == "FAIL"


def test_doctor_agy_environment_override(healthy, monkeypatch):
    home, db = healthy
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(db))
    assert doctor.diagnose(home)["exit_code"] == 2
    agy = home / ".gemini/config/hooks.json"
    agy.write_text(json.dumps({"usage-writer": {"Stop": [{"command":
        f"env AI_USAGE_DB_PATH={home}/wrong.db {sys.executable} track_usage.py"}]}}))
    assert _rows(doctor.diagnose(home))["agy.db.1"]["status"] == "FAIL"


def test_doctor_missing_db_never_creates_it(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_USAGE_DB_PATH", raising=False)
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1))
    before = set(tmp_path.rglob("*"))
    report = doctor.diagnose(tmp_path)
    assert report["exit_code"] == 1
    assert set(tmp_path.rglob("*")) == before
    assert _rows(report)["retention.loaded"]["status"] == "WARN"


def test_doctor_live_wal_never_writes_sidecars(healthy):
    home, db = healthy
    connection = sqlite3.connect(db)
    try:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("UPDATE sessions SET title='uncheckpointed'")
        connection.commit()
        files = [db, Path(str(db) + "-wal"), Path(str(db) + "-shm")]
        before = {path: path.read_bytes() for path in files}
        report = doctor.diagnose(home)
        assert _rows(report)["db.wal"]["status"] == "WARN"
        assert before == {path: path.read_bytes() for path in files}
    finally:
        connection.close()


def test_doctor_invalid_agy_json(healthy):
    home, _ = healthy
    (home / ".gemini/config/hooks.json").write_text("{broken")
    report = doctor.diagnose(home)
    assert report["exit_code"] == 1
    assert _rows(report)["agy.config"]["status"] == "FAIL"


def test_doctor_newest_backup_and_age(healthy):
    home, db = healthy
    backup = db.parent / "backups/backup.db"
    old_time = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
    os.utime(backup, (old_time, old_time))
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    row = _rows(report)["backups.newest"]
    assert row["status"] == "WARN" and row["age_seconds"] > doctor.STALE_SECONDS
    latest = backup.with_name("latest.db")
    latest.write_bytes(b"latest")
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["backups.newest"]["path"] == str(latest)


def test_doctor_accepts_missing_backups_when_retention_disables_them(healthy):
    home, db = healthy
    for backup in (db.parent / "backups").iterdir():
        backup.unlink()
    assert _rows(doctor.diagnose(home))["backups.newest"]["status"] == "WARN"
    plist = home / "Library/LaunchAgents" / f"{doctor.LABEL}.plist"
    plist.write_bytes(plistlib.dumps({"ProgramArguments": ["python", "codex_retention.py", "--apply", "--no-backup"]}))
    report = doctor.diagnose(home)
    assert _rows(report)["backups.newest"]["status"] == "OK"
    assert report["exit_code"] == 2

def test_doctor_nonzero_launchctl_means_not_loaded(healthy, monkeypatch):
    home, _ = healthy
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args[0], 1, "", "not found"))
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["retention.loaded"]["detail"] == "not loaded"


def test_doctor_healthy_launcher_executes_stub_writer(healthy, tmp_path):
    home, db = healthy
    publisher_dir = home / ".codex/usage-publisher"
    stage = tmp_path / "stub-release"
    writer = stage / CODEX.PUBLISHER_RELATIVE_PATH
    writer.parent.mkdir(parents=True)
    writer.write_text(
        "import json, sys\n"
        "print(json.dumps({'stub': True, 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    stub_digest = CODEX._artifact_digest(stage)
    stub_release = publisher_dir / "releases" / stub_digest
    stage.rename(stub_release)
    current = publisher_dir / "current"
    current.unlink()
    current.symlink_to(Path("releases") / stub_digest)

    rows = _rows(doctor.diagnose(home))
    assert rows["codex.Stop.launcher"]["status"] == "OK"
    assert rows["codex.Stop.current"]["status"] == "OK"
    assert rows["codex.Stop.release"]["status"] == "OK"

    hooks_doc = json.loads((home / ".codex/hooks.json").read_text())
    stop_command = hooks_doc["hooks"]["Stop"][0]["hooks"][0]["command"]
    proc = subprocess.Popen(
        ["/bin/sh", "-c", stop_command],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = proc.communicate(timeout=10)
    assert proc.returncode == 0, stderr
    assert json.loads(stdout) == {
        "stub": True,
        "argv": ["--db", str(db), "--deadline-seconds", "25"],
    }


@pytest.mark.parametrize(
    "build_command",
    [
        lambda launcher, writer, db: shlex.join([sys.executable, "-c", "pass", str(launcher), "--db", str(db)]),
        lambda launcher, writer, db: shlex.join([sys.executable, "-c", "pass", str(writer), "--db", str(db)]),
        lambda launcher, writer, db: f"sh -c 'true {shlex.quote(str(launcher))} --db {shlex.quote(str(db))}'",
        lambda launcher, writer, db: shlex.join(["sh", "-c", "true", str(launcher), "--db", str(db)]),
        lambda launcher, writer, db: shlex.join([sys.executable, "-u", str(launcher), "--db", str(db)]),
    ],
)
def test_doctor_rejects_masquerading_codex_hooks(healthy, build_command):
    home, db = healthy
    publisher_dir = home / ".codex/usage-publisher"
    launcher = publisher_dir / CODEX.LAUNCHER_NAME
    writer = (publisher_dir / "current").resolve() / CODEX.PUBLISHER_RELATIVE_PATH
    _change_hook(home, "codex", "Stop", "command", build_command(launcher, writer, db))
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 1
    assert rows["codex.Stop.present"]["status"] == "FAIL"
    assert "codex.Stop.launcher" not in rows


def test_doctor_uses_actual_codex_interpreter_position(healthy):
    home, db = healthy
    launcher = home / ".codex/usage-publisher" / CODEX.LAUNCHER_NAME
    missing = home / "python-missing"

    _change_hook(
        home,
        "codex",
        "Stop",
        "command",
        "env FOO=bar " + shlex.join([str(missing), str(launcher), "--db", str(db)]),
    )
    rows = _rows(doctor.diagnose(home))
    assert rows["codex.Stop.present"]["status"] == "OK"
    assert rows["codex.Stop.interpreter"]["status"] == "FAIL"
    assert rows["codex.Stop.interpreter"]["detail"] == str(missing)

    _change_hook(
        home,
        "codex",
        "Stop",
        "command",
        "env FOO=bar " + shlex.join([sys.executable, str(launcher), "--db", str(db)]),
    )
    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 2
    assert rows["codex.Stop.interpreter"]["status"] == "OK"


def test_doctor_symlinked_codex_dir_accepts_canonical_and_rejects_symlinked_publisher(healthy, tmp_path):
    home, db = healthy
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    real_codex = real_home / ".codex"
    (home / ".codex").rename(real_codex)
    (home / ".codex").symlink_to(real_codex)

    canonical_launcher = real_codex / "usage-publisher" / CODEX.LAUNCHER_NAME
    cmd = "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
        sys.executable, str(canonical_launcher), "--db", str(db), "--deadline-seconds", "25",
    ])
    for event in CODEX.HOOK_EVENTS:
        _change_hook(home, "codex", event, "command", cmd)

    report = doctor.diagnose(home)
    rows = _rows(report)
    assert report["exit_code"] == 2
    assert rows["codex.Stop.launcher"]["status"] == "OK"
    assert rows["codex.Stop.current"]["status"] == "OK"
    assert rows["codex.Stop.release"]["status"] == "OK"
    assert rows["codex.Stop.digest"]["status"] == "WARN"
    assert rows["codex.Stop.interpreter"]["status"] == "OK"

    publisher_dir = real_codex / "usage-publisher"
    real_publisher = real_codex / "real-usage-publisher"
    publisher_dir.rename(real_publisher)
    publisher_dir.symlink_to(real_publisher)
    bad_rows = _rows(doctor.diagnose(home))
    assert bad_rows["codex.Stop.launcher"]["status"] == "FAIL"
    assert bad_rows["codex.Stop.current"]["status"] == "FAIL"


def test_doctor_unverified_codex_interpreter_warns_without_executing(healthy, tmp_path):
    home, db = healthy
    launcher = home / ".codex/usage-publisher" / CODEX.LAUNCHER_NAME
    marker = tmp_path / "executed.marker"
    fake_exec = tmp_path / "fake-python"
    fake_exec.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n", encoding="utf-8")
    fake_exec.chmod(0o755)

    candidates = [fake_exec]
    if Path("/usr/bin/true").exists():
        candidates.append(Path("/usr/bin/true"))
    for candidate in candidates:
        cmd = "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
            str(candidate), str(launcher), "--db", str(db), "--deadline-seconds", "25",
        ])
        _change_hook(home, "codex", "Stop", "command", cmd)
        report = doctor.diagnose(home)
        row = _rows(report)["codex.Stop.interpreter"]
        assert report["exit_code"] == 2
        assert row["status"] == "WARN"
        assert "unverified" in row["detail"].lower()
        assert "trusted pinned python" in row["detail"].lower()
    assert not marker.exists()

    # Non-executable Codex interpreter remains FAIL.
    fake_exec.chmod(0o644)
    _change_hook(
        home,
        "codex",
        "Stop",
        "command",
        "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
            str(fake_exec), str(launcher), "--db", str(db), "--deadline-seconds", "25",
        ]),
    )
    failed = doctor.diagnose(home)
    assert failed["exit_code"] == 1
    assert _rows(failed)["codex.Stop.interpreter"]["status"] == "FAIL"

    # Other providers keep executable-only interpreter checks.
    fake_exec.chmod(0o755)
    _change_hook(home, "codex", "Stop", "command", "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
        sys.executable, str(launcher), "--db", str(db), "--deadline-seconds", "25",
    ]))
    claude_cfg = home / ".claude/settings.json"
    claude_doc = json.loads(claude_cfg.read_text())
    claude_cmd = claude_doc["hooks"]["Stop"][0]["hooks"][0]["command"].replace(sys.executable, str(fake_exec))
    _change_hook(home, "claude", "Stop", "command", claude_cmd)
    claude_report = doctor.diagnose(home)
    assert claude_report["exit_code"] == 2
    assert _rows(claude_report)["claude.Stop.interpreter"]["status"] == "OK"
    assert not marker.exists()


def test_doctor_codex_interpreter_aliases_and_fs_errors(healthy, tmp_path, monkeypatch):
    home, db = healthy
    launcher = home / ".codex/usage-publisher" / CODEX.LAUNCHER_NAME

    custom_alias = tmp_path / "custom-runner"
    custom_alias.symlink_to(sys.executable)
    _change_hook(
        home,
        "codex",
        "Stop",
        "command",
        "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
            str(custom_alias), str(launcher), "--db", str(db), "--deadline-seconds", "25",
        ]),
    )
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["codex.Stop.interpreter"]["status"] == "OK"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(bin_dir))
    _change_hook(home, "codex", "Stop", "command", shlex.join(["python", str(launcher), "--db", str(db)]))
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["codex.Stop.interpreter"]["status"] == "OK"

    pinned = tmp_path / "pinned-python"
    pinned.write_text("#!/bin/sh\n", encoding="utf-8")
    pinned.chmod(0o755)
    hardlink = tmp_path / "hardlink-alias"
    os.link(pinned, hardlink)
    monkeypatch.setattr(sys, "executable", str(pinned))
    hardlink_cmd = "PYTHONDONTWRITEBYTECODE=1 " + shlex.join([
        str(hardlink), str(launcher), "--db", str(db), "--deadline-seconds", "25",
    ])
    for event in CODEX.HOOK_EVENTS:
        _change_hook(home, "codex", event, "command", hardlink_cmd)
    report = doctor.diagnose(home)
    assert report["exit_code"] == 2
    assert _rows(report)["codex.Stop.interpreter"]["status"] == "OK"

    monkeypatch.setattr(doctor.os.path, "samefile", lambda *a, **kw: (_ for _ in ()).throw(OSError("stat failed")))
    report = doctor.diagnose(home)
    row = _rows(report)["codex.Stop.interpreter"]
    assert report["exit_code"] == 2
    assert row["status"] == "WARN"
    assert "unverified" in row["detail"].lower()

@pytest.fixture
def native_home(tmp_path, monkeypatch):
    home = tmp_path / 'native-home'
    home.mkdir()
    db = home / '.local/share/ai-usage/usage.db'
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as connection:
        connection.executescript((doctor.PROJECT_ROOT / 'native/writer/schema.sql').read_text())
        connection.execute('PRAGMA user_version=1')
        for provider in ("codex", "claude-code", "antigravity"):
            connection.execute("INSERT INTO sessions(session_id,provider,timestamp,date,model,updated_at) VALUES(?,?,'t','d','m',?)", (provider + ':test', provider, datetime.now(timezone.utc).isoformat()))
    executable = Path(os.environ.get('AI_USAGE_TEST_BINARY', str(doctor.PROJECT_ROOT / 'target/release/ai-usage-dashboard')))
    for provider, flag, root in [('codex','--codex-home', home/'.codex'), ('claude','--claude-home',home/'.claude'), ('agy','--gemini-home',home/'.gemini')]:
        subprocess.run([str(executable),'install-hooks',provider,flag,str(root),'--db',str(db)], check=True, capture_output=True)
    backup = db.parent / 'backups' / 'sample.db'
    backup.parent.mkdir()
    backup.write_bytes(b'fixture')
    plist = home / 'Library/LaunchAgents' / (doctor.LABEL + '.plist')
    plist.parent.mkdir(parents=True)
    plist.write_text('<plist/>')
    log = home / '.codex/usage-retention/retention.log'
    log.parent.mkdir(parents=True)
    log.write_text('fixture completed\n')
    monkeypatch.delenv('AI_USAGE_DB_PATH', raising=False)
    monkeypatch.setattr(doctor.subprocess, 'run', lambda *a,**k: subprocess.CompletedProcess(a[0], 0))
    return home, db


def test_native_hooks_are_verified_without_executing_them(native_home):
    home, _ = native_home
    report = doctor.diagnose(home)
    assert report['exit_code'] == 0
    rows = _rows(report)
    for provider,event in [('codex','Stop'),('claude','Stop'),('agy','Stop')]:
        assert rows[f'{provider}.{event}.present']['status'] == 'OK'
        assert rows[f'{provider}.{event}.release']['status'] == 'OK'
        assert rows[f'{provider}.{event}.db']['status'] == 'OK'


def test_doctor_accepts_native_setup_under_a_symlinked_user_home(native_home, tmp_path):
    home, _ = native_home
    real = tmp_path / 'physical home'
    home.rename(real)
    home.symlink_to(real, target_is_directory=True)
    for inspected in (home, real):
        rows = _rows(doctor.diagnose(inspected))
        for provider, events in doctor.EVENTS.items():
            for event in events:
                for check in ('present', 'release', 'db'):
                    assert rows[f'{provider}.{event}.{check}']['status'] == 'OK'


def test_native_hook_cannot_reenter_the_provider_home_from_inside_a_publisher(native_home):
    home, _ = native_home
    claude = home / '.claude'
    publisher = claude / 'usage-publisher'
    loopback = publisher / 'back-to-home'
    loopback.symlink_to(claude, target_is_directory=True)
    config = claude / 'settings.json'
    config.write_text(config.read_text().replace(str(publisher), str(loopback / publisher.name)))
    rows = _rows(doctor.diagnose(home))
    assert rows['claude.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('provider,directory,flag', [
    ('codex', '.codex', '--codex-home'),
    ('claude', '.claude', '--claude-home'),
    ('agy', '.gemini', '--gemini-home'),
])
@pytest.mark.parametrize('command_path', ['alias', 'real'])
def test_native_hooks_accept_symlinked_provider_home(
    native_home, tmp_path, provider, directory, flag, command_path,
):
    home, db = native_home
    alias = home / directory
    real = tmp_path / (provider + '-real-home')
    alias.rename(real)
    alias.symlink_to(real, target_is_directory=True)
    exe = Path(os.environ.get('AI_USAGE_TEST_BINARY', str(doctor.PROJECT_ROOT / 'target/release/ai-usage-dashboard')))
    install_home = alias if command_path == 'alias' else real
    with subprocess.Popen(
        [str(exe), 'install-hooks', provider, flag, str(install_home), '--db', str(db)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, (stdout, stderr)
    rows = _rows(doctor.diagnose(home))
    for event in doctor.EVENTS[provider]:
        assert rows[f'{provider}.{event}.present']['status'] == 'OK'
        assert rows[f'{provider}.{event}.release']['status'] == 'OK'


@pytest.mark.parametrize('component', ['publisher', 'releases', 'release', 'executable'])
def test_native_hook_rejects_symlinks_below_aliased_provider_home(native_home, tmp_path, component):
    home, _ = native_home
    alias = home / '.claude'
    real = tmp_path / 'claude-real-home'
    alias.rename(real)
    alias.symlink_to(real, target_is_directory=True)
    config = json.loads((alias / 'settings.json').read_text())
    executable = Path(shlex.split(config['hooks']['Stop'][0]['hooks'][0]['command'])[0])
    publisher = real / 'usage-publisher'
    target = {
        'publisher': publisher,
        'releases': publisher / 'releases',
        'release': real / executable.relative_to(alias).parent,
        'executable': real / executable.relative_to(alias),
    }[component]
    moved = tmp_path / 'outside-publisher'
    target.rename(moved)
    target.symlink_to(moved, target_is_directory=component != 'executable')
    rows = _rows(doctor.diagnose(home))
    assert rows['claude.Stop.present']['status'] == 'OK'
    assert rows['claude.Stop.release']['status'] == 'FAIL'


@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_legacy_hooks_accept_symlinked_provider_home(healthy, tmp_path, provider):
    home, _ = healthy
    alias = home / f'.{provider}'
    real = tmp_path / (provider + '-real-home')
    alias.rename(real)
    alias.symlink_to(real, target_is_directory=True)
    rows = _rows(doctor.diagnose(home))
    for event in doctor.EVENTS[provider]:
        assert rows[f'{provider}.{event}.present']['status'] == 'OK'
        assert rows[f'{provider}.{event}.release']['status'] == 'OK'


def test_native_hook_rejects_missing_or_tampered_binary(native_home):
    home, _ = native_home
    hooks = json.loads((home/'.codex/hooks.json').read_text())
    command = hooks['hooks']['Stop'][0]['hooks'][0]['command']
    program = Path(shlex.split(command)[0])
    program.write_bytes(b'bad')
    assert _rows(doctor.diagnose(home))['codex.Stop.release']['status'] == 'FAIL'


def test_native_hook_rejects_shell_wrappers_and_wrong_database(native_home):
    home, db = native_home
    path = home/'.codex/hooks.json'
    config = json.loads(path.read_text())
    handler = config['hooks']['Stop'][0]['hooks'][0]
    original = handler['command']
    handler['command'] = 'sh -c ' + shlex.quote(original)
    path.write_text(json.dumps(config))
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'FAIL'
    handler['command'] = original.replace(str(db), str(db.with_name('wrong.db')))
    path.write_text(json.dumps(config))
    assert _rows(doctor.diagnose(home))['codex.Stop.db']['status'] == 'FAIL'


def test_native_hook_does_not_follow_symlinked_release(native_home, tmp_path):
    home, _ = native_home
    hooks = json.loads((home / '.codex/hooks.json').read_text())
    executable = Path(shlex.split(hooks['hooks']['Stop'][0]['hooks'][0]['command'])[0])
    moved = tmp_path / 'outside-release'
    executable.parent.rename(moved)
    executable.parent.symlink_to(moved)
    assert _rows(doctor.diagnose(home))['codex.Stop.release']['status'] == 'FAIL'


def test_native_doctor_never_runs_a_publisher(native_home, tmp_path):
    home, db = native_home
    marker = tmp_path / 'executed'
    publisher = home / '.codex/usage-publisher'
    payload = ('#!/bin/sh\ntouch ' + shlex.quote(str(marker)) + '\n').encode()
    import hashlib
    digest = hashlib.sha256(payload).hexdigest()
    program = publisher / 'releases' / digest / 'ai-usage-dashboard'
    program.parent.mkdir()
    program.write_bytes(payload)
    program.chmod(0o755)
    _change_hook(home, 'codex', 'Stop', 'command', shlex.join([str(program), 'codex-hook', '--db', str(db)]))
    rows = _rows(doctor.diagnose(home))
    assert rows['codex.Stop.release']['status'] == 'OK'
    assert not marker.exists()


def test_doctor_rejects_shell_running_legacy_publisher(healthy):
    home, db = healthy
    launcher = home / '.codex/usage-publisher/launch.py'
    _change_hook(home, 'codex', 'Stop', 'command', shlex.join(['/bin/sh', str(launcher), '--db', str(db)]))
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'FAIL'


def test_agy_missing_stop_not_masked_by_postinvocation(native_home):
    home, _ = native_home
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    del doc['agy-token-tracker']['Stop']
    path.write_text(json.dumps(doc))
    rows = _rows(doctor.diagnose(home))
    assert rows['agy.PostInvocation.present']['status'] == 'OK'
    assert rows['agy.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('mode', ['unrelated', 'other_event', 'disabled', 'wrapper'])
def test_agy_legacy_exception_requires_enabled_stop_tracker(native_home, mode):
    home, _ = native_home
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    del doc['agy-token-tracker']['Stop']
    legacy = {'type': 'command', 'command': f'{sys.executable} {home}/track_usage.py'}
    if mode == 'unrelated':
        doc['unrelated'] = {'Stop': [legacy]}
    elif mode == 'other_event':
        doc['usage-writer'] = {'PostInvocation': [legacy]}
    elif mode == 'disabled':
        doc['usage-writer'] = {'enabled': False, 'Stop': [legacy]}
    else:
        doc['usage-writer'] = {'Stop': [{'type': 'command', 'command': f'/bin/echo {home}/track_usage.py'}]}
    path.write_text(json.dumps(doc))
    assert _rows(doctor.diagnose(home))['agy.Stop.present']['status'] == 'FAIL'


def test_agy_duplicate_stop_is_failure(native_home):
    home, _ = native_home
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    doc['agy-token-tracker']['Stop'].append(dict(doc['agy-token-tracker']['Stop'][0]))
    path.write_text(json.dumps(doc))
    assert _rows(doctor.diagnose(home))['agy.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('provider,envvar,old_dir,flag,filename', [
    ('codex', 'CODEX_HOME', '.codex', '--codex-home', 'hooks.json'),
    ('claude', 'CLAUDE_CONFIG_DIR', '.claude', '--claude-home', 'settings.json'),
    ('agy', 'GEMINI_HOME', '.gemini', '--gemini-home', 'config/hooks.json'),
])
def test_doctor_uses_provider_homes_when_home_not_explicit(native_home, tmp_path, monkeypatch, provider, envvar, old_dir, flag, filename):
    home, db = native_home
    alternate = home / f'{provider} alternate'
    exe = Path(os.environ.get('AI_USAGE_TEST_BINARY', str(doctor.PROJECT_ROOT / 'target/release/ai-usage-dashboard')))
    proc = subprocess.Popen([str(exe), 'install-hooks', provider, flag, str(alternate), '--db', str(db)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate(timeout=10)
    assert proc.returncode == 0, (stdout, stderr)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv(envvar, str(alternate))
    rows = _rows(doctor.diagnose())
    assert rows[f'{provider}.config']['status'] == 'OK'
    assert rows[f'{provider}.config']['detail'] == str(alternate / filename)
    assert rows[f'{provider}.Stop.present']['status'] == 'OK'
    assert rows[f'{provider}.Stop.release']['status'] == 'OK'
    isolated = _rows(doctor.diagnose(home))
    assert isolated[f'{provider}.config']['detail'] == str(home / old_dir / filename)
    assert isolated[f'{provider}.Stop.release']['status'] == 'OK'


@pytest.mark.parametrize('envvar', ['CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'GEMINI_HOME'])
def test_empty_provider_home_uses_default(native_home, monkeypatch, envvar):
    home, _ = native_home
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv(envvar, '')
    rows = _rows(doctor.diagnose())
    assert all(rows[f'{p}.Stop.present']['status'] == 'OK' for p in ('codex', 'claude', 'agy'))


def test_doctor_accepts_custom_interpreter_for_exact_prior_codex_command(healthy, tmp_path):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    launcher = home / '.codex/usage-publisher/launch.py'
    for event in CODEX.HOOK_EVENTS:
        deadline = '2.5' if event in ('Interrupt', 'SessionEnd') else '25'
        command = 'PYTHONDONTWRITEBYTECODE=1 ' + shlex.join([
            str(alias), str(launcher), '--db', str(db), '--deadline-seconds', deadline,
        ])
        _change_hook(home, 'codex', event, 'command', command)
    rows = _rows(doctor.diagnose(home))
    for event in CODEX.HOOK_EVENTS:
        assert rows[f'codex.{event}.present']['status'] == 'OK'
        assert rows[f'codex.{event}.release']['status'] == 'OK'
        assert rows[f'codex.{event}.interpreter']['status'] == 'OK'


@pytest.mark.parametrize('mutation', ['relative-db', 'wrong-deadline', 'wrong-pin'])
def test_doctor_rejects_uncorroborated_custom_codex_command(healthy, tmp_path, mutation):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    prefix = 'PYTHONDONTWRITEBYTECODE=1 '
    parts = [str(alias), str(home / '.codex/usage-publisher/launch.py'), '--db', str(db), '--deadline-seconds', '25']
    if mutation == 'relative-db':
        parts[3] = 'relative.db'
    elif mutation == 'wrong-deadline':
        parts[5] = '17'
    else:
        prefix += 'CODEX_USAGE_PUBLISHER_SHA256=' + 'b' * 64 + ' '
    _change_hook(home, 'codex', 'Stop', 'command', prefix + shlex.join(parts))
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('kind, status', [('echo', 'WARN'), ('missing', 'FAIL')])
def test_doctor_reports_unverified_custom_executable(healthy, tmp_path, kind, status):
    home, db = healthy
    executable = '/bin/echo' if kind == 'echo' else str(tmp_path / 'missing-custom-runtime')
    command = 'PYTHONDONTWRITEBYTECODE=1 ' + shlex.join([
        executable, str(home / '.codex/usage-publisher/launch.py'), '--db', str(db), '--deadline-seconds', '25',
    ])
    _change_hook(home, 'codex', 'Stop', 'command', command)
    assert _rows(doctor.diagnose(home))['codex.Stop.interpreter']['status'] == status


def test_doctor_accepts_matching_pinned_custom_codex_command(healthy, tmp_path):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    root = home / '.codex/usage-publisher'
    pin = (root / 'current').readlink().name
    command = f'PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={pin} ' + shlex.join([
        str(alias), str(root / 'launch.py'), '--db', str(db), '--deadline-seconds', '25',
    ])
    _change_hook(home, 'codex', 'Stop', 'command', command)
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'OK'


@pytest.mark.parametrize('event', ['Interrupt', 'SessionEnd'])
def test_doctor_rejects_nonhistorical_event_deadline(healthy, tmp_path, event):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    command = 'PYTHONDONTWRITEBYTECODE=1 ' + shlex.join([
        str(alias), str(home / '.codex/usage-publisher/launch.py'), '--db', str(db), '--deadline-seconds', '17',
    ])
    _change_hook(home, 'codex', event, 'command', command)
    assert _rows(doctor.diagnose(home))[f'codex.{event}.present']['status'] == 'FAIL'


@pytest.mark.parametrize('value', [None, 42, {}, []])
@pytest.mark.parametrize('provider', ['codex', 'agy'])
def test_doctor_handles_non_string_hook_command(healthy, provider, value):
    home, _ = healthy
    if provider == 'codex':
        _change_hook(home, 'codex', 'Stop', 'command', value)
    else:
        path = home / '.gemini/config/hooks.json'
        doc = json.loads(path.read_text())
        doc['agy-token-tracker']['Stop'][0]['command'] = value
        path.write_text(json.dumps(doc))
    assert _rows(doctor.diagnose(home))[f'{provider}.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('mutation', ['no-env', 'no-deadline', 'extra', 'relative-interpreter', 'other-env'])
def test_doctor_rejects_near_matches_to_custom_interpreter_legacy(healthy, tmp_path, mutation):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    launcher = home / '.codex/usage-publisher/launch.py'
    prefix = 'PYTHONDONTWRITEBYTECODE=1 '
    parts = [str(alias), str(launcher), '--db', str(db), '--deadline-seconds', '25']
    if mutation == 'no-env':
        prefix = ''
    elif mutation == 'no-deadline':
        parts = parts[:-2]
    elif mutation == 'extra':
        parts.append('--unexpected')
    elif mutation == 'relative-interpreter':
        parts[0] = 'custom-codex-executable'
    else:
        prefix += 'UNRELATED=1 '
    _change_hook(home, 'codex', 'Stop', 'command', prefix + shlex.join(parts))
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'FAIL'


def test_agy_duplicate_native_and_legacy_stop_is_failure(native_home):
    home, _ = native_home
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    doc['usage-writer'] = {'Stop': [{'type': 'command', 'command': f'{sys.executable} {home}/track_usage.py'}]}
    path.write_text(json.dumps(doc))
    row = _rows(doctor.diagnose(home))['agy.Stop.present']
    assert row['status'] == 'FAIL'
    assert '1 native' in row['detail'] and '1 legacy' in row['detail']


def test_agy_legacy_stop_alone_is_detected(healthy):
    home, _ = healthy
    rows = _rows(doctor.diagnose(home))
    assert rows['agy.Stop.present']['status'] == 'OK'
    assert rows['agy.Stop.legacy']['status'] == 'WARN'
    assert rows['agy.PostInvocation.present']['status'] == 'WARN'


@pytest.mark.parametrize('suffix', [' && true', ' | cat', '; true'])
def test_agy_legacy_stop_rejects_shell_chains(healthy, suffix):
    home, _ = healthy
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    doc['agy-token-tracker']['Stop'][0]['command'] += suffix
    path.write_text(json.dumps(doc))
    assert _rows(doctor.diagnose(home))['agy.Stop.present']['status'] == 'FAIL'


@pytest.mark.parametrize('db_arg', ['separate', 'equals'])
def test_agy_legacy_stop_accepts_database_option(healthy, db_arg):
    home, db = healthy
    path = home / '.gemini/config/hooks.json'
    doc = json.loads(path.read_text())
    args = ['--db', str(db)] if db_arg == 'separate' else [f'--db={db}']
    doc['agy-token-tracker']['Stop'][0]['command'] = shlex.join([
        sys.executable, str(home / 'track_usage.py'), *args,
    ])
    path.write_text(json.dumps(doc))
    rows = _rows(doctor.diagnose(home))
    assert rows['agy.Stop.present']['status'] == 'OK'
    assert rows['agy.db.1']['status'] == 'OK'


def test_claude_dir_fallback_and_precedence(native_home, monkeypatch):
    home, db = native_home
    alternate = home / 'alternate claude'
    exe = Path(os.environ.get('AI_USAGE_TEST_BINARY', str(doctor.PROJECT_ROOT / 'target/release/ai-usage-dashboard')))
    proc = subprocess.Popen([str(exe), 'install-hooks', 'claude', '--claude-home', str(alternate), '--db', str(db)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate(timeout=10)
    assert proc.returncode == 0, (stdout, stderr)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', '')
    monkeypatch.setenv('CLAUDE_DIR', str(alternate))
    assert _rows(doctor.diagnose())['claude.config']['detail'] == str(alternate / 'settings.json')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(home / '.claude'))
    assert _rows(doctor.diagnose())['claude.config']['detail'] == str(home / '.claude/settings.json')


@pytest.mark.parametrize('prefix', ['env PYTHONDONTWRITEBYTECODE=1 ', 'CODEX_USAGE_PUBLISHER_SHA256=abc PYTHONDONTWRITEBYTECODE=1 '])
def test_custom_interpreter_requires_prior_installer_prefix_order(healthy, tmp_path, prefix):
    home, db = healthy
    alias = tmp_path / 'custom-codex-executable'
    alias.symlink_to(Path(sys.executable))
    command = prefix + shlex.join([str(alias), str(home / '.codex/usage-publisher/launch.py'), '--db', str(db), '--deadline-seconds', '25'])
    _change_hook(home, 'codex', 'Stop', 'command', command)
    assert _rows(doctor.diagnose(home))['codex.Stop.present']['status'] == 'FAIL'


def test_stable_native_launcher_checks_active_release_without_execution(native_home):
    import hashlib
    home, db = native_home
    root = home / '.codex/usage-publisher'
    launcher = root / 'launch.py'
    binary = Path(os.environ.get('AI_USAGE_TEST_BINARY', str(doctor.PROJECT_ROOT / 'target/release/ai-usage-dashboard')))
    payload = binary.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    release = root / 'releases' / digest / 'ai-usage-dashboard'
    launcher.write_bytes(payload)
    launcher.chmod(0o700)
    if not release.exists():
        release.parent.mkdir(parents=True)
        release.write_bytes(payload)
        release.chmod(0o700)
    _change_hook(home, 'codex', 'Stop', 'command', shlex.join([str(launcher), 'codex-hook', '--db', str(db), '--deadline-seconds', '25']))
    rows = _rows(doctor.diagnose(home))
    assert rows['codex.Stop.present']['status'] == 'OK'
    assert rows['codex.Stop.release']['status'] == 'OK'
    release.write_bytes(b'tampered')
    assert _rows(doctor.diagnose(home))['codex.Stop.release']['status'] == 'FAIL'
    release.write_bytes(payload)
    outside = home / 'outside-release'
    release.parent.rename(outside)
    release.parent.symlink_to(outside)
    assert _rows(doctor.diagnose(home))['codex.Stop.release']['status'] == 'FAIL'
